package com.elex.service;

import com.elex.client.WebClientRequestForwarder;
import com.elex.config.LlmQueueProperties;
import com.elex.exception.QueueFullException;
import com.elex.model.QueuedHttpRequest;
import com.elex.model.QueuedHttpResponse;
import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.http.MediaType;
import org.springframework.stereotype.Service;
import reactor.core.publisher.Mono;

import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.Semaphore;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * 串行队列业务服务。
 *
 * <p>内部维护一个有界阻塞队列和一个单独 worker 线程，
 * 所有进入该服务的请求都会按入队顺序逐个转发到上游。</p>
 */
@Service
public class LlmQueueService {
    public static final String SOURCE_SERVICE_HEADER = "X-Llm-Queue-Source-Service";
    private static final Logger log = LoggerFactory.getLogger(LlmQueueService.class);
    private static final byte[] FREE_MEMORY_PAYLOAD =
            "{\"unload_models\":true,\"free_memory\":true}".getBytes(StandardCharsets.UTF_8);

    private final BlockingQueue<QueuedHttpTask> queue;
    private final Semaphore slots;
    private final WebClientRequestForwarder forwarder;
    private final PromptTaskExecutor promptTaskExecutor;
    private final LlmQueueProperties properties;
    private final AtomicBoolean running = new AtomicBoolean(false);
    private volatile String lastSourceService = "";
    private volatile String activeService = "";
    private Thread worker;

    /**
     * 创建队列服务。
     *
     * @param forwarder          实际执行 HTTP 转发的组件
     * @param promptTaskExecutor promot/prompt 异步任务执行器
     * @param properties         队列容量和超时配置
     */
    public LlmQueueService(
            WebClientRequestForwarder forwarder,
            PromptTaskExecutor promptTaskExecutor,
            LlmQueueProperties properties
    ) {
        if (properties.getCapacity() <= 0) {
            throw new IllegalArgumentException("llm.queue.capacity 必须大于 0");
        }
        this.queue = new ArrayBlockingQueue<>(properties.getCapacity());
        this.slots = new Semaphore(properties.getCapacity());
        this.forwarder = forwarder;
        this.promptTaskExecutor = promptTaskExecutor;
        this.properties = properties;
    }

    /**
     * Spring 容器启动后启动后台 worker。
     */
    @PostConstruct
    void start() {
        if (!running.compareAndSet(false, true)) {
            return;
        }
        worker = new Thread(this::runLoop, "llm-queue-worker");
        worker.setDaemon(false);
        worker.start();
        log.info(
                "llm queue worker started capacity={} currentQueueSize={} remainingCapacity={} occupiedSlots={}",
                properties.getCapacity(),
                queue.size(),
                queue.remainingCapacity(),
                occupiedSlots()
        );
    }

    /**
     * Spring 容器关闭时停止 worker。
     */
    @PreDestroy
    void stop() {
        running.set(false);
        if (worker != null) {
            worker.interrupt();
        }
        log.info(
                "llm queue worker stopping currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                queue.size(),
                queue.remainingCapacity(),
                occupiedSlots(),
                properties.getCapacity()
        );
    }

    /**
     * 提交请求到串行队列。
     *
     * @param request 待转发请求
     * @return 请求完成后的上游响应；队列满或超时时返回错误信号
     */
    public Mono<QueuedHttpResponse> enqueue(QueuedHttpRequest request) {
        if (!running.get() || !slots.tryAcquire()) {
            log.warn(
                    "queue enqueue rejected targetPath={} running={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                    request.uri().getRawPath(),
                    running.get(),
                    queue.size(),
                    queue.remainingCapacity(),
                    occupiedSlots(),
                    properties.getCapacity()
            );
            return Mono.error(new QueueFullException());
        }
        QueuedHttpTask task = new QueuedHttpTask(request, slots::release);
        if (!queue.offer(task)) {
            slots.release();
            log.warn(
                    "queue enqueue rejected after slot acquired targetPath={} running={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                    request.uri().getRawPath(),
                    running.get(),
                    queue.size(),
                    queue.remainingCapacity(),
                    occupiedSlots(),
                    properties.getCapacity()
            );
            return Mono.error(new QueueFullException());
        }
        log.info(
                "queue enqueue success targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                request.uri().getRawPath(),
                queue.size(),
                queue.remainingCapacity(),
                occupiedSlots(),
                properties.getCapacity()
        );
        return Mono.fromFuture(task.future())
                .timeout(properties.getRequestTimeout())
                .doOnCancel(() -> {
                    task.cancel();
                    log.warn(
                            "queue request cancelled targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                            request.uri().getRawPath(),
                            queue.size(),
                            queue.remainingCapacity(),
                            occupiedSlots(),
                            properties.getCapacity()
                    );
                });
    }

    /**
     * 查询当前等待执行的任务数量。
     *
     * @return 队列中尚未被 worker 取出的任务数
     */
    public int queueSize() {
        return queue.size();
    }

    /**
     * 当前等待队列是否已满。
     *
     * @return true 表示无法再接收新的等待任务
     */
    public boolean isQueueFull() {
        return slots.availablePermits() == 0;
    }

    public int capacity() {
        return properties.getCapacity();
    }

    public int occupiedSlots() {
        return properties.getCapacity() - slots.availablePermits();
    }

    public int remainingSlots() {
        return slots.availablePermits();
    }

    public String activeService() {
        return activeService;
    }

    /**
     * 单 worker 消费循环。
     *
     * <p>这里是串行保证的核心：同一时间只有该线程会调用上游转发器。</p>
     */
    private void runLoop() {
        while (running.get() || !queue.isEmpty()) {
            try {
                QueuedHttpTask task = queue.take();
                if (task.future().isCancelled()) {
                    log.warn("queue task skipped because requester cancelled targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                            task.request().uri().getRawPath(),
                            queue.size(),
                            queue.remainingCapacity(),
                            occupiedSlots(),
                            properties.getCapacity());
                    continue;
                }
                String sourceService = extractSourceService(task.request());
                activeService = sourceService;
                try {
                    maybeFreeMemoryOnServiceSwitch(sourceService);
                    log.info("queue task started sourceService={} targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                            sourceService.isEmpty() ? "-" : sourceService,
                            task.request().uri().getRawPath(),
                            queue.size(),
                            queue.remainingCapacity(),
                            occupiedSlots(),
                            properties.getCapacity());
                    task.complete(forwardQueuedTask(task));
                    log.info("queue task completed sourceService={} targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={}",
                            sourceService.isEmpty() ? "-" : sourceService,
                            task.request().uri().getRawPath(),
                            queue.size(),
                            queue.remainingCapacity(),
                            occupiedSlots(),
                            properties.getCapacity());
                } catch (Exception e) {
                    log.warn("queue task failed sourceService={} targetPath={} currentQueueSize={} remainingCapacity={} occupiedSlots={} capacity={} error={}",
                            sourceService.isEmpty() ? "-" : sourceService,
                            task.request().uri().getRawPath(),
                            queue.size(),
                            queue.remainingCapacity(),
                            occupiedSlots(),
                            properties.getCapacity(),
                            e.getMessage());
                    task.fail(e);
                } finally {
                    activeService = "";
                }
            } catch (InterruptedException e) {
                if (!running.get()) {
                    Thread.currentThread().interrupt();
                    return;
                }
            }
        }
    }

    private QueuedHttpResponse forwardQueuedTask(QueuedHttpTask task) throws Exception {
        if (promptTaskExecutor.supports(task.request())) {
            return promptTaskExecutor.executeAndWait(task.request(), () -> running.get() && !task.isCancelled());
        }
        return forwarder.forward(task.request());
    }

    private void maybeFreeMemoryOnServiceSwitch(String sourceService) {
        if (!properties.isFreeMemoryOnServiceSwitch() || sourceService.isEmpty()) {
            return;
        }
        String previous = lastSourceService;
        lastSourceService = sourceService;
        if (previous.isEmpty() || previous.equals(sourceService)) {
            return;
        }
        String freePath = properties.getFreeMemoryPath();
        if (freePath == null || freePath.isBlank()) {
            return;
        }
        String normalizedPath = freePath.trim().startsWith("/") ? freePath.trim() : "/" + freePath.trim();
        HttpHeaders headers = new HttpHeaders();
        headers.setContentType(MediaType.APPLICATION_JSON);
        QueuedHttpRequest freeRequest = QueuedHttpRequest.of(
                HttpMethod.POST,
                URI.create(normalizedPath),
                headers,
                FREE_MEMORY_PAYLOAD
        );
        try {
            QueuedHttpResponse resp = forwarder.forward(freeRequest);
            log.info("service switched {} -> {}, invoked ComfyUI {} status={}",
                    previous, sourceService, normalizedPath, resp.statusCode());
        } catch (Exception e) {
            log.warn("service switched {} -> {}, failed to invoke ComfyUI {}: {}",
                    previous, sourceService, normalizedPath, e.getMessage());
        }
    }

    private static String extractSourceService(QueuedHttpRequest request) {
        String value = request.headers().getFirst(SOURCE_SERVICE_HEADER);
        return value == null ? "" : value.trim();
    }
}
