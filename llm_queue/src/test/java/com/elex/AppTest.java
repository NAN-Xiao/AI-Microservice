package com.elex;

import com.elex.service.LlmQueueService;
import com.elex.model.QueuedHttpRequest;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpMethod;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;

import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
class AppTest {
    private static final AtomicInteger ACTIVE_REQUESTS = new AtomicInteger();
    private static final AtomicInteger MAX_ACTIVE_REQUESTS = new AtomicInteger();
    private static final AtomicInteger PROMOT_REQUESTS = new AtomicInteger();
    private static final AtomicInteger FREE_REQUESTS = new AtomicInteger();
    private static final AtomicInteger HISTORY_POLLS = new AtomicInteger();
    private static final Map<String, AtomicInteger> HISTORY_POLLS_BY_TASK = new ConcurrentHashMap<>();
    private static final List<String> UPSTREAM_BODIES = Collections.synchronizedList(new ArrayList<>());
    private static volatile CountDownLatch uploadBlockLatch;
    private static HttpServer upstream;
    private static ExecutorService upstreamExecutor;

    @LocalServerPort
    int port;

    @Autowired
    LlmQueueService queueService;

    @BeforeEach
    void resetState() {
        System.clearProperty("llm.queue.config-file");
        ACTIVE_REQUESTS.set(0);
        MAX_ACTIVE_REQUESTS.set(0);
        PROMOT_REQUESTS.set(0);
        FREE_REQUESTS.set(0);
        HISTORY_POLLS.set(0);
        HISTORY_POLLS_BY_TASK.clear();
        UPSTREAM_BODIES.clear();
        uploadBlockLatch = null;
    }

    @AfterAll
    static void stopUpstream() {
        if (upstream != null) {
            upstream.stop(0);
        }
        if (upstreamExecutor != null) {
            upstreamExecutor.shutdownNow();
        }
    }

    @DynamicPropertySource
    static void registerProperties(DynamicPropertyRegistry registry) {
        ensureUpstreamStarted();
        registry.add("llm.queue.target-base-url", () -> "http://127.0.0.1:" + upstream.getAddress().getPort());
        registry.add("llm.queue.capacity", () -> "20");
        registry.add("llm.queue.request-timeout", () -> "10s");
        registry.add("llm.queue.upstream-timeout", () -> "5s");
        registry.add("llm.queue.history-poll-interval", () -> "100ms");
        registry.add("llm.queue.async-task-paths[0]", () -> "/promot");
        registry.add("llm.queue.async-task-paths[1]", () -> "/prompt");
        registry.add("llm.queue.history-path", () -> "/history");
        registry.add("llm.queue.max-in-memory-size", () -> String.valueOf(2 * 1024 * 1024));
        registry.add("server.port", () -> "0");
    }

    @Test
    void proxyRequestsAreForwardedDirectlyWithoutQueueHeader() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        List<CompletableFuture<HttpResponse<String>>> futures = new ArrayList<>();
        for (int i = 0; i < 6; i++) {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create("http://127.0.0.1:" + port + "/proxy/api/see-through/convert"))
                    .POST(HttpRequest.BodyPublishers.ofString("convert-" + i))
                    .build();
            futures.add(client.sendAsync(request, HttpResponse.BodyHandlers.ofString()));
        }

        CompletableFuture.allOf(futures.toArray(new CompletableFuture[0])).get();

        for (CompletableFuture<HttpResponse<String>> future : futures) {
            assertEquals(200, future.get().statusCode());
            assertTrue(future.get().body().startsWith("convert-ok:convert-"));
        }
        assertEquals(6, UPSTREAM_BODIES.size());
        assertTrue(MAX_ACTIVE_REQUESTS.get() > 1);
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void nonQueuedProxyRequestsAreForwardedDirectly() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        List<CompletableFuture<HttpResponse<String>>> futures = new ArrayList<>();
        for (int i = 0; i < 6; i++) {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create("http://127.0.0.1:" + port + "/proxy/upload/image"))
                    .POST(HttpRequest.BodyPublishers.ofString("upload-" + i))
                    .build();
            futures.add(client.sendAsync(request, HttpResponse.BodyHandlers.ofString()));
        }

        CompletableFuture.allOf(futures.toArray(new CompletableFuture[0])).get();

        for (CompletableFuture<HttpResponse<String>> future : futures) {
            assertEquals(200, future.get().statusCode());
            assertTrue(future.get().body().startsWith("upload-ok:upload-"));
        }
        assertEquals(6, UPSTREAM_BODIES.size());
        assertTrue(MAX_ACTIVE_REQUESTS.get() > 1);
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void headerMarkedProxyRequestsEnterQueue() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        List<CompletableFuture<HttpResponse<String>>> futures = new ArrayList<>();
        for (int i = 0; i < 6; i++) {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create("http://127.0.0.1:" + port + "/proxy/upload/image"))
                    .header("llm_queue_request", "true")
                    .POST(HttpRequest.BodyPublishers.ofString("header-upload-" + i))
                    .build();
            futures.add(client.sendAsync(request, HttpResponse.BodyHandlers.ofString()));
        }

        CompletableFuture.allOf(futures.toArray(new CompletableFuture[0])).get();

        for (CompletableFuture<HttpResponse<String>> future : futures) {
            assertEquals(200, future.get().statusCode());
            assertTrue(future.get().body().startsWith("upload-ok:header-upload-"));
        }
        assertEquals(6, UPSTREAM_BODIES.size());
        assertEquals(1, MAX_ACTIVE_REQUESTS.get());
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void promotRequestsWaitForHistoryBeforeNextTaskStarts() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        List<CompletableFuture<HttpResponse<String>>> futures = new ArrayList<>();
        for (int i = 0; i < 2; i++) {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create("http://127.0.0.1:" + port + "/proxy/promot"))
                    .header("llm_queue_request", "true")
                    .POST(HttpRequest.BodyPublishers.ofString("promot-" + i))
                    .build();
            futures.add(client.sendAsync(request, HttpResponse.BodyHandlers.ofString()));
        }

        CompletableFuture.allOf(futures.toArray(new CompletableFuture[0])).get();

        for (CompletableFuture<HttpResponse<String>> future : futures) {
            assertEquals(200, future.get().statusCode());
            assertTrue(future.get().body().contains("prompt_id"));
        }
        assertEquals(2, UPSTREAM_BODIES.size());
        assertTrue(HISTORY_POLLS.get() >= 4);
        assertTrue(HISTORY_POLLS_BY_TASK.values().stream().allMatch(count -> count.get() >= 2));
        assertEquals(1, MAX_ACTIVE_REQUESTS.get());
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void proxyReturnsTargetServiceResponse() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/proxy/v1/created"))
                .POST(HttpRequest.BodyPublishers.ofString("create-request"))
                .build();

        HttpResponse<String> response = client.send(request, HttpResponse.BodyHandlers.ofString());

        assertEquals(201, response.statusCode());
        assertEquals("target-created", response.body());
        assertEquals("from-upstream", response.headers().firstValue("X-Upstream-Result").orElse(""));
        assertEquals(1, UPSTREAM_BODIES.size());
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void proxyForwardsLargeBinaryResponse() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/proxy/view?filename=result.psd"))
                .GET()
                .build();

        HttpResponse<byte[]> response = client.send(request, HttpResponse.BodyHandlers.ofByteArray());

        assertEquals(200, response.statusCode());
        assertEquals(1024 * 1024, response.body().length);
        assertTrue(Arrays.equals(largePayload(), response.body()));
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void healthDoesNotEnterQueue() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/health/"))
                .GET()
                .build();

        HttpResponse<String> response = client.send(request, HttpResponse.BodyHandlers.ofString());

        assertEquals(200, response.statusCode());
        assertTrue(response.body().contains("\"status\":\"UP\""));
        assertTrue(response.body().contains("\"capacity\":20"));
        assertTrue(response.body().contains("\"queueFull\":false"));
        assertEquals(0, UPSTREAM_BODIES.size());
        assertEquals(0, queueService.queueSize());

        HttpRequest proxyStatusReq = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/proxy/queue/status"))
                .GET()
                .build();
        HttpResponse<String> proxyStatusResp = client.send(proxyStatusReq, HttpResponse.BodyHandlers.ofString());
        assertEquals(200, proxyStatusResp.statusCode());
        assertTrue(proxyStatusResp.body().contains("\"remainingSlots\":20"));
    }

    @Test
    void serviceSwitchTriggersComfyFreeMemoryOnce() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        String[] services = {"depth_anything", "depth_anything", "mmaudio"};
        for (int i = 0; i < services.length; i++) {
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create("http://127.0.0.1:" + port + "/proxy/promot"))
                    .header("llm_queue_request", "1")
                    .header("X-Llm-Queue-Source-Service", services[i])
                    .POST(HttpRequest.BodyPublishers.ofString("svc-" + i))
                    .build();
            HttpResponse<String> resp = client.send(request, HttpResponse.BodyHandlers.ofString());
            assertEquals(200, resp.statusCode());
        }
        assertEquals(1, FREE_REQUESTS.get());
    }

    @Test
    void unmatchedPathDoesNotEnterQueue() throws Exception {
        HttpClient client = HttpClient.newHttpClient();
        HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/v1/chat/completions"))
                .POST(HttpRequest.BodyPublishers.ofString("request"))
                .build();

        HttpResponse<String> response = client.send(request, HttpResponse.BodyHandlers.ofString());

        assertEquals(404, response.statusCode());
        assertEquals(0, UPSTREAM_BODIES.size());
        assertEquals(0, queueService.queueSize());
    }

    @Test
    void headerMarkedUploadReturnsTooManyRequestsWhenQueueIsFull() throws Exception {
        uploadBlockLatch = new CountDownLatch(1);
        List<QueuedHttpRequest> queuedRequests = new ArrayList<>();
        for (int i = 0; i < 20; i++) {
            queuedRequests.add(QueuedHttpRequest.of(
                    HttpMethod.POST,
                    URI.create("/upload/image"),
                    new HttpHeaders(),
                    ("queued-upload-" + i).getBytes(StandardCharsets.UTF_8)
            ));
        }
        List<CompletableFuture<?>> accepted = new ArrayList<>();
        for (QueuedHttpRequest queuedRequest : queuedRequests) {
            accepted.add(queueService.enqueue(queuedRequest).toFuture());
        }

        HttpClient client = HttpClient.newHttpClient();
        HttpRequest rejectedRequest = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:" + port + "/proxy/upload/image"))
                .header("llm_queue_request", "true")
                .POST(HttpRequest.BodyPublishers.ofString("header-marked-should-not-upload"))
                .build();
        HttpResponse<String> rejected = client.send(rejectedRequest, HttpResponse.BodyHandlers.ofString());

        assertEquals(429, rejected.statusCode());
        assertTrue(rejected.body().contains("queue is full"));

        uploadBlockLatch.countDown();
        CompletableFuture.allOf(accepted.toArray(new CompletableFuture[0])).get();
        uploadBlockLatch = null;
        assertEquals(20, UPSTREAM_BODIES.size());
        assertTrue(UPSTREAM_BODIES.stream().noneMatch("header-marked-should-not-upload"::equals));
        assertEquals(0, queueService.queueSize());
    }

    private static void ensureUpstreamStarted() {
        if (upstream != null) {
            return;
        }
        try {
            upstream = HttpServer.create(new InetSocketAddress(0), 0);
        } catch (Exception e) {
            throw new IllegalStateException("启动测试上游服务失败", e);
        }
        upstream.createContext("/api/see-through/convert", exchange -> {
            int active = ACTIVE_REQUESTS.incrementAndGet();
            MAX_ACTIVE_REQUESTS.updateAndGet(previous -> Math.max(previous, active));
            try {
                sleepQuietly(80);
                String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                UPSTREAM_BODIES.add(body);
                byte[] response = ("convert-ok:" + body).getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200, response.length);
                try (OutputStream responseBody = exchange.getResponseBody()) {
                    responseBody.write(response);
                }
            } finally {
                ACTIVE_REQUESTS.decrementAndGet();
                exchange.close();
            }
        });
        upstream.createContext("/upload/image", exchange -> {
            int active = ACTIVE_REQUESTS.incrementAndGet();
            MAX_ACTIVE_REQUESTS.updateAndGet(previous -> Math.max(previous, active));
            try {
                awaitUploadRelease();
                sleepQuietly(80);
                String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                UPSTREAM_BODIES.add(body);
                byte[] response = ("upload-ok:" + body).getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200, response.length);
                try (OutputStream responseBody = exchange.getResponseBody()) {
                    responseBody.write(response);
                }
            } finally {
                ACTIVE_REQUESTS.decrementAndGet();
                exchange.close();
            }
        });
        upstream.createContext("/promot", exchange -> {
            int active = ACTIVE_REQUESTS.incrementAndGet();
            MAX_ACTIVE_REQUESTS.updateAndGet(previous -> Math.max(previous, active));
            try {
                int index = PROMOT_REQUESTS.incrementAndGet();
                String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                UPSTREAM_BODIES.add(body);
                byte[] response = ("{\"prompt_id\":\"task-" + index + "\"}").getBytes(StandardCharsets.UTF_8);
                exchange.sendResponseHeaders(200, response.length);
                try (OutputStream responseBody = exchange.getResponseBody()) {
                    responseBody.write(response);
                }
            } finally {
                ACTIVE_REQUESTS.decrementAndGet();
                exchange.close();
            }
        });
        upstream.createContext("/history", exchange -> {
            int active = ACTIVE_REQUESTS.incrementAndGet();
            MAX_ACTIVE_REQUESTS.updateAndGet(previous -> Math.max(previous, active));
            try {
                int poll = HISTORY_POLLS.incrementAndGet();
                String path = exchange.getRequestURI().getPath();
                String taskId = path.substring("/history/".length());
                int taskPoll = HISTORY_POLLS_BY_TASK.computeIfAbsent(taskId, ignored -> new AtomicInteger())
                        .incrementAndGet();
                boolean completed = taskPoll >= 2;
                byte[] response = historyResponse(taskId, completed).getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().set("Content-Type", "application/json");
                exchange.sendResponseHeaders(200, response.length);
                try (OutputStream responseBody = exchange.getResponseBody()) {
                    responseBody.write(response);
                }
            } finally {
                ACTIVE_REQUESTS.decrementAndGet();
                exchange.close();
            }
        });
        upstream.createContext("/v1/created", exchange -> {
            ACTIVE_REQUESTS.incrementAndGet();
            try {
                String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                UPSTREAM_BODIES.add(body);
                byte[] response = "target-created".getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().set("X-Upstream-Result", "from-upstream");
                exchange.sendResponseHeaders(201, response.length);
                try (OutputStream responseBody = exchange.getResponseBody()) {
                    responseBody.write(response);
                }
            } finally {
                ACTIVE_REQUESTS.decrementAndGet();
                exchange.close();
            }
        });
        upstream.createContext("/view", exchange -> {
            byte[] response = largePayload();
            exchange.getResponseHeaders().set("Content-Type", "application/octet-stream");
            exchange.sendResponseHeaders(200, response.length);
            try (OutputStream responseBody = exchange.getResponseBody()) {
                responseBody.write(response);
            } finally {
                exchange.close();
            }
        });
        upstream.createContext("/free", exchange -> {
            String body = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
            if (body.contains("\"unload_models\":true")) {
                FREE_REQUESTS.incrementAndGet();
            }
            byte[] response = "{}".getBytes(StandardCharsets.UTF_8);
            exchange.sendResponseHeaders(200, response.length);
            try (OutputStream responseBody = exchange.getResponseBody()) {
                responseBody.write(response);
            } finally {
                exchange.close();
            }
        });
        upstreamExecutor = Executors.newCachedThreadPool();
        upstream.setExecutor(upstreamExecutor);
        upstream.start();
    }

    private static void sleepQuietly(long millis) {
        try {
            Thread.sleep(millis);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static void awaitUploadRelease() {
        CountDownLatch latch = uploadBlockLatch;
        if (latch == null) {
            return;
        }
        try {
            latch.await();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static byte[] largePayload() {
        byte[] payload = new byte[1024 * 1024];
        for (int i = 0; i < payload.length; i++) {
            payload[i] = (byte) (i % 251);
        }
        return payload;
    }

    private static String historyResponse(String taskId, boolean completed) {
        if (!completed) {
            return "{\"" + taskId + "\":{\"status\":{\"completed\":false,\"status_str\":\"running\"},\"outputs\":{}}}";
        }
        return "{\"" + taskId + "\":{\"status\":{\"completed\":true,\"status_str\":\"success\"},\"outputs\":{\"9\":{}}}}";
    }
}
