/*
 * RecuClient: sends receipt photos to the reçu API and prints the BeeSpace expense-sheet lines it returns.
 *
 * Plain Java 11+, no external library: java.net.http.HttpClient for HTTP, javax.crypto.Mac for the signature, and a
 * small JSON reader at the end of this file. Copy the parts you need into BeeSpace's own code.
 *
 * ── What the API does ─────────────────────────────────────────────────────────────────────────────────────────────
 * You POST one or more receipt photos to  {RECU_API}/receipts . reçu reads each one (OCR) and answers, per photo,
 * with a status and, when the receipt is usable, one line of the BeeSpace expense sheet (date, column, amount). The
 * answer also carries those lines as a ready-to-import CSV.
 *
 * ── The three credentials (from Munisys IT, read here from environment variables) ─────────────────────────────────
 *   RECU_API             base URL, e.g. https://recu.munisys.example/beespace/v1
 *   RECU_API_KEY         "bsk_…": says WHO is calling; sent in the X-API-Key header
 *   RECU_SIGNING_SECRET  "bss_…": proves it; NEVER sent, only used to compute the signature
 * Keep the key and the secret on the server (never in a browser or a mobile app, never in source control).
 *
 * ── The signature (every request must carry one) ──────────────────────────────────────────────────────────────────
 *   1. build the request body ONCE, as bytes (here: a multipart/form-data body with the photos)
 *   2. ts  = current time in Unix seconds, as text ("1798200000")
 *   3. signed bytes = ts + "." + body bytes
 *   4. sig = HMAC-SHA256(key = signing secret as UTF-8, data = signed bytes), written as 64 lowercase hex characters
 *   5. send headers  X-API-Key: <key>,  X-Timestamp: <ts>,  X-Signature: v1=<sig>  with exactly those body bytes
 * reçu refuses (401) a missing or revoked key, a wrong signature, a timestamp more than 5 minutes off its clock, and
 * the same signed request sent twice. So: keep the server clock on NTP, and sign each request again (retries too).
 *
 * ── Usage ─────────────────────────────────────────────────────────────────────────────────────────────────────────
 *   java RecuClient.java receipt1.jpg [receipt2.jpg ...] [--employee EMP-042]
 *   java RecuClient.java --self-test           checks the signature code against the documented test value
 *   java RecuClient.java --demo <case> receipt.jpg
 *       TESTING ONLY, shows how each refusal looks:  wrong-secret | expired | replay | bad-key | no-key
 * (Java 11+ runs a single source file directly; or compile it: javac RecuClient.java && java RecuClient …)
 */

import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.PrintStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

public class RecuClient {

    // reçu's defaults (Munisys IT can change them on the server): 10 photos per call, 8 MB per photo
    static final int MAX_IMAGES = 10;
    static final long MAX_IMAGE_BYTES = 8L * 1024 * 1024;

    // the documented test value (API_INTEGRATION.md, "Signature"): the same in Node, Python, OpenSSL and here
    static final String TEST_SECRET = "bss_EXAMPLE_ONLY_do_not_use_9f2c4e7a1b3d5f60";
    static final String TEST_TIMESTAMP = "1798200000";
    static final String TEST_BODY = "{\"employee_ref\":\"EMP-042\",\"images\":[{\"filename\":\"lunch.jpg\",\"content\":\"/9j/4AAQSkZJRgABAQ\"}]}";
    static final String TEST_SIGNATURE = "eb1fe66b44afc002421d85d2967c748ad734b7e2253a4efcb98b64ce8267dc29";

    static final PrintStream out = new PrintStream(new FileOutputStream(FileDescriptor.out), true, StandardCharsets.UTF_8);

    public static void main(String[] args) throws Exception {
        List<Path> files = new ArrayList<>();
        String employee = null;
        String demo = null;
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--self-test": System.exit(selfTest() ? 0 : 1); break;
                case "--employee": employee = args[++i]; break;
                case "--demo": demo = args[++i]; break;
                default: files.add(Path.of(args[i]));
            }
        }
        if (files.isEmpty()) {
            out.println("Usage: java RecuClient.java receipt1.jpg [receipt2.jpg ...] [--employee EMP-042]");
            out.println("       java RecuClient.java --self-test");
            System.exit(2);
        }

        String api = env("RECU_API").replaceAll("/+$", "");
        String key = env("RECU_API_KEY");
        String secret = env("RECU_SIGNING_SECRET");

        // a friendly check before sending (reçu enforces the same limits and answers with a message if exceeded)
        if (files.size() > MAX_IMAGES) out.println("Note: " + files.size() + " photos; re\u00e7u accepts " + MAX_IMAGES + " per call by default.");
        for (Path f : files) {
            if (!Files.isRegularFile(f)) fail("No such file: " + f);
            if (Files.size(f) > MAX_IMAGE_BYTES) out.println("Note: " + f.getFileName() + " is over 8 MB; re\u00e7u will mark it failed.");
        }

        // ---- 1. the body, built ONCE (these exact bytes are signed and sent)
        String boundary = "----recu" + Long.toHexString(new SecureRandom().nextLong());
        byte[] body = multipartBody(files, employee, boundary);

        // ---- 2-4. timestamp and signature (the --demo cases change one thing, to show the refusal it causes)
        long now = System.currentTimeMillis() / 1000;
        String ts = String.valueOf("expired".equals(demo) ? now - 600 : now);
        String signingSecret = "wrong-secret".equals(demo) ? "bss_this_is_not_beespace_secret_0000000000000" : secret;
        String signature = "v1=" + sign(signingSecret, ts, body);
        if ("bad-key".equals(demo)) key = "bsk_" + randomBase64Url(32);

        // ---- 5. the request
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(api + "/receipts"))
                .timeout(Duration.ofSeconds(120))                       // ~2 s per photo, read one after another
                .header("Content-Type", "multipart/form-data; boundary=" + boundary)
                .header("X-Timestamp", ts)
                .header("X-Signature", signature)
                .POST(HttpRequest.BodyPublishers.ofByteArray(body));
        if (!"no-key".equals(demo)) request.header("X-API-Key", key);

        out.println("POST " + api + "/receipts  (" + files.size() + " photo(s), " + body.length + " bytes)");
        out.println("  X-API-Key:   " + ("no-key".equals(demo) ? "(not sent)" : key.substring(0, Math.min(12, key.length())) + "\u2026"));
        out.println("  X-Timestamp: " + ts);
        out.println("  X-Signature: " + signature);

        HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();
        int code = handle(http.send(request.build(), HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)));
        if ("replay".equals(demo)) {
            out.println("\nThe same signed request again (a replay):");
            code = handle(http.send(request.build(), HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8)));
        }
        System.exit(code == 200 ? 0 : 1);
    }

    // ── The signature ────────────────────────────────────────────────────────────────────────────────────────────

    /** hex( HMAC-SHA256( secret, timestamp + "." + body ) ), lowercase, 64 characters. */
    static String sign(String secret, String timestamp, byte[] body) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        mac.update((timestamp + ".").getBytes(StandardCharsets.UTF_8));
        byte[] digest = mac.doFinal(body);
        StringBuilder hex = new StringBuilder(64);
        for (byte b : digest) hex.append(String.format("%02x", b));
        return hex.toString();
    }

    /** Recomputes the documented test value: run it once to check this code before calling the server. */
    static boolean selfTest() throws Exception {
        String got = sign(TEST_SECRET, TEST_TIMESTAMP, TEST_BODY.getBytes(StandardCharsets.UTF_8));
        boolean ok = got.equals(TEST_SIGNATURE);
        out.println("Signature test value");
        out.println("  secret    " + TEST_SECRET);
        out.println("  timestamp " + TEST_TIMESTAMP);
        out.println("  body      " + TEST_BODY);
        out.println("  expected  v1=" + TEST_SIGNATURE);
        out.println("  computed  v1=" + got);
        out.println(ok ? "PASS: Java computes the documented signature." : "FAIL: the signature code differs from the documentation.");
        return ok;
    }

    // ── The multipart body ──────────────────────────────────────────────────────────────────────────────────────

    /** Field "employee_ref" (optional) and one "images" file part per photo, in order. */
    static byte[] multipartBody(List<Path> files, String employee, String boundary) throws Exception {
        java.io.ByteArrayOutputStream b = new java.io.ByteArrayOutputStream();
        String crlf = "\r\n";
        if (employee != null) {
            b.write(("--" + boundary + crlf + "Content-Disposition: form-data; name=\"employee_ref\"" + crlf + crlf
                    + employee + crlf).getBytes(StandardCharsets.UTF_8));
        }
        for (Path f : files) {
            String name = f.getFileName().toString().replace("\"", "_");
            b.write(("--" + boundary + crlf
                    + "Content-Disposition: form-data; name=\"images\"; filename=\"" + name + "\"" + crlf
                    + "Content-Type: " + contentType(name) + crlf + crlf).getBytes(StandardCharsets.UTF_8));
            b.write(Files.readAllBytes(f));
            b.write(crlf.getBytes(StandardCharsets.UTF_8));
        }
        b.write(("--" + boundary + "--" + crlf).getBytes(StandardCharsets.UTF_8));
        return b.toByteArray();
    }

    static String contentType(String name) {
        String n = name.toLowerCase(Locale.ROOT);
        if (n.endsWith(".png")) return "image/png";
        if (n.endsWith(".webp")) return "image/webp";
        return "image/jpeg";                                   // reçu checks the real type from the file's bytes
    }

    // ── The answer ──────────────────────────────────────────────────────────────────────────────────────────────

    static final String[][] COLUMNS = { {"petit_dejeuner", "Petit d\u00e9jeuner"}, {"dejeuner", "D\u00e9jeuner"}, {"diner", "D\u00eener"},
            {"hotel", "H\u00f4tel"}, {"parking", "Parking"}, {"divers", "Divers"} };

    /** Prints the result (200) or explains the refusal; returns the HTTP status. */
    @SuppressWarnings("unchecked")
    static int handle(HttpResponse<String> response) {
        int code = response.statusCode();
        Object parsed;
        try { parsed = Json.parse(response.body()); } catch (RuntimeException e) { parsed = null; }
        Map<String, Object> json = parsed instanceof Map ? (Map<String, Object>) parsed : new LinkedHashMap<>();
        String message = String.valueOf(json.getOrDefault("error", response.body()));
        out.println("\nHTTP " + code);

        if (code == 200) {
            out.println("batch " + json.get("batch_id"));
            for (Object o : (List<Object>) json.get("receipts")) {
                Map<String, Object> r = (Map<String, Object>) o;
                Map<String, Object> row = (Map<String, Object>) r.get("row");
                String line = "";
                if (row != null) {
                    for (String[] c : COLUMNS) {
                        Object amount = row.get(c[0]);
                        if (amount != null && !amount.toString().isEmpty()) line = row.get("date") + "  " + c[1] + "  " + amount + " MAD";
                    }
                }
                out.println("  #" + r.get("position") + " " + r.get("filename") + ": " + r.get("status") + (line.isEmpty() ? "" : "   " + line));
                // ok: import it · needs_review: import it and ask the employee to check · incomplete: ask for what is
                // listed in "missing" (date only: the line is there with an empty date; column: no line yet) ·
                // failed: ask for a better photo
                for (Object p : (List<Object>) r.get("problems")) out.println("      - " + p);
                List<Object> missing = (List<Object>) r.get("missing");
                if (missing != null && !missing.isEmpty()) out.println("      missing: " + String.join(", ", missing.stream().map(String::valueOf).toArray(String[]::new)));
            }
            out.println("\nBeeSpace CSV (the usable receipts, ready to import):");
            out.print(json.get("csv"));
            return code;
        }

        // every refusal carries {"error": "<message>"}; the hint says what to do about it
        String hint;
        switch (code) {
            case 400: hint = "Bad request: check the photos (1 to " + MAX_IMAGES + " per call) and the body."; break;
            case 401:
                if (message.contains("API key")) hint = "The API key is missing, wrong or revoked: check RECU_API_KEY with Munisys IT.";
                else if (message.contains("Missing request signature")) hint = "Send X-Timestamp and X-Signature with every request.";
                else if (message.contains("expired")) hint = "The timestamp is more than 5 minutes off: sync this server's clock (NTP).";
                else if (message.contains("already used")) hint = "The same signed request was sent twice: sign each request again, retries too.";
                else hint = "The signature doesn't match: check RECU_SIGNING_SECRET, and send exactly the bytes you signed.";
                break;
            case 413: hint = "The request is too large: send fewer or smaller photos (8 MB each at most)."; break;
            case 415: hint = "Send multipart/form-data or application/json."; break;
            case 429: hint = "Too many calls: wait " + response.headers().firstValue("Retry-After").orElse("a few") + " s, then retry (signed again)."; break;
            case 503: hint = "re\u00e7u's OCR service is unavailable: retry later."; break;
            default: hint = code >= 500 ? "Server error: retry later; tell Munisys IT the time of the call." : "Unexpected answer.";
        }
        out.println("re\u00e7u refused the call: " + message);
        out.println(hint);
        return code;
    }

    // ── Small helpers ───────────────────────────────────────────────────────────────────────────────────────────

    static String env(String name) {
        String v = System.getenv(name);
        if (v == null || v.isEmpty()) fail("Set the environment variable " + name + " (given by Munisys IT).");
        return v;
    }

    static String randomBase64Url(int bytes) {
        byte[] b = new byte[bytes];
        new SecureRandom().nextBytes(b);
        return Base64.getUrlEncoder().withoutPadding().encodeToString(b);
    }

    static void fail(String message) {
        System.err.println(message);
        System.exit(2);
    }

    /** A minimal JSON reader (objects -> LinkedHashMap, arrays -> ArrayList, numbers -> Long or Double). */
    static final class Json {
        private final String s;
        private int i;
        private Json(String s) { this.s = s; }

        static Object parse(String text) {
            Json p = new Json(text);
            Object v = p.value();
            p.ws();
            if (p.i != p.s.length()) throw new IllegalArgumentException("trailing characters at " + p.i);
            return v;
        }

        private Object value() {
            ws();
            if (i >= s.length()) throw new IllegalArgumentException("unexpected end");
            char c = s.charAt(i);
            if (c == '{') return object();
            if (c == '[') return array();
            if (c == '"') return string();
            if (s.startsWith("true", i)) { i += 4; return Boolean.TRUE; }
            if (s.startsWith("false", i)) { i += 5; return Boolean.FALSE; }
            if (s.startsWith("null", i)) { i += 4; return null; }
            return number();
        }

        private Map<String, Object> object() {
            Map<String, Object> m = new LinkedHashMap<>();
            i++;
            ws();
            if (s.charAt(i) == '}') { i++; return m; }
            while (true) {
                ws();
                String k = string();
                ws();
                expect(':');
                m.put(k, value());
                ws();
                if (s.charAt(i) == ',') { i++; continue; }
                expect('}');
                return m;
            }
        }

        private List<Object> array() {
            List<Object> a = new ArrayList<>();
            i++;
            ws();
            if (s.charAt(i) == ']') { i++; return a; }
            while (true) {
                a.add(value());
                ws();
                if (s.charAt(i) == ',') { i++; continue; }
                expect(']');
                return a;
            }
        }

        private String string() {
            expect('"');
            StringBuilder b = new StringBuilder();
            while (true) {
                char c = s.charAt(i++);
                if (c == '"') return b.toString();
                if (c != '\\') { b.append(c); continue; }
                char e = s.charAt(i++);
                switch (e) {
                    case 'n': b.append('\n'); break;
                    case 'r': b.append('\r'); break;
                    case 't': b.append('\t'); break;
                    case 'b': b.append('\b'); break;
                    case 'f': b.append('\f'); break;
                    case 'u': b.append((char) Integer.parseInt(s.substring(i, i + 4), 16)); i += 4; break;
                    default: b.append(e);                       // \" \\ \/
                }
            }
        }

        private Object number() {
            int start = i;
            while (i < s.length() && "+-0123456789.eE".indexOf(s.charAt(i)) >= 0) i++;
            String n = s.substring(start, i);
            if (n.isEmpty()) throw new IllegalArgumentException("unexpected character at " + start);
            return n.matches("-?\\d+") ? (Object) Long.parseLong(n) : (Object) Double.parseDouble(n);
        }

        private void ws() { while (i < s.length() && Character.isWhitespace(s.charAt(i))) i++; }

        private void expect(char c) {
            if (s.charAt(i) != c) throw new IllegalArgumentException("expected '" + c + "' at " + i);
            i++;
        }
    }
}
