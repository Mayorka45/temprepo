# reçu API: credentials and signing (for BeeSpace developers)

Full reference: `API_INTEGRATION.md` (request format: section 5, all errors: section 6).

## 1. Address

| | |
|---|---|
| Base URL | `http://SERVER_IP:4100/beespace/v1` (direct), or `https://<your proxy name>/beespace/v1` (through your reverse proxy) |
| Send receipts | `POST {base}/receipts` (JSON or multipart/form-data, signed) |
| Health (no key needed) | `GET {base}/health` → `{"ok":true,"db":true,"ocr":true}` |

## 2. What you receive

| | Looks like | Role | Sent on the wire? |
|---|---|---|---|
| Key id | `#1` | Our reference for your key (rotation, revocation, support) | No |
| API key | `bsk_` + 43 characters | Says **who** is calling | Yes, in `X-API-Key` |
| Signing secret | `bss_` + 43 characters | **Proves** it is you: signs every request | **Never** |

Both are given once, over a secure channel. Store them in environment variables (`RECU_API_KEY`,
`RECU_SIGNING_SECRET`) or your secret store (Vault, Azure Key Vault, AWS Secrets Manager…). Never in source code,
git, logs, tickets or email. One key per environment (test, production).

## 3. Signing a request

1. Build the request body **once**, as bytes. These exact bytes are signed **and** sent: don't let the HTTP
   library re-serialise or rebuild it after signing.
2. Take the current time in **Unix seconds** (10 digits), as text: `ts`.
3. Signed bytes = `ts` + `.` + body bytes. Nothing else: no method, path or other header.
4. HMAC-SHA256 of the signed bytes, with the **whole** secret text (`bss_…`, UTF-8) as the key.
5. Write the result as **lowercase hex** (64 characters).
6. Send the headers:

```
X-API-Key:   bsk_…
X-Timestamp: 1798200000
X-Signature: v1=<64 lowercase hex characters>
```

Sign again for every attempt, retries included: a signed request is accepted once only.

Check your code with these fixed inputs before calling the server. Node, Python, OpenSSL and Java all give this:

| | |
|---|---|
| Secret | `bss_EXAMPLE_ONLY_do_not_use_9f2c4e7a1b3d5f60` |
| Timestamp | `1798200000` |
| Body (exact bytes) | `{"employee_ref":"EMP-042","images":[{"filename":"lunch.jpg","content":"/9j/4AAQSkZJRgABAQ"}]}` |
| Expected | `X-Signature: v1=eb1fe66b44afc002421d85d2967c748ad734b7e2253a4efcb98b64ce8267dc29` |

```bash
printf '%s.%s' 1798200000 '{"employee_ref":"EMP-042","images":[{"filename":"lunch.jpg","content":"/9j/4AAQSkZJRgABAQ"}]}' \
  | openssl dgst -sha256 -hmac 'bss_EXAMPLE_ONLY_do_not_use_9f2c4e7a1b3d5f60'
java examples/java/RecuClient.java --self-test          # PASS
```

Java (11+, no library), from `examples/java/RecuClient.java`:

```java
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;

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

// usage
String ts = String.valueOf(System.currentTimeMillis() / 1000);          // seconds, not milliseconds
String signature = "v1=" + sign(System.getenv("RECU_SIGNING_SECRET"), ts, body);   // body: the bytes you send
```

## 4. Errors

Every refusal answers `{"error": "<message>"}`; nothing is read or stored.

| Status | Message | Meaning / fix |
|---|---|---|
| `401` | `Missing or invalid API key.` | `X-API-Key` absent, mistyped or revoked |
| `401` | `Missing request signature.` | `X-Timestamp` isn't 10 digits (milliseconds?) or `X-Signature` isn't `v1=` + 64 lowercase hex |
| `401` | `Invalid request signature.` | Wrong secret, or the bytes sent differ from the bytes signed |
| `401` | `The request signature has expired: sign with the current time.` | Timestamp more than 5 minutes from our clock (check NTP) |
| `401` | `This signed request was already used.` | Same signature sent twice (a retry not re-signed) |
| `400` | `10 images per call at most.` / `Send at least one image.` | Photos per call: 1 to 10 |
| `413` | `The request is too big.` | Whole body over the limit |
| `415` | `Send the receipts as application/json or multipart/form-data.` | Other `Content-Type` |
| `429` | `Too many requests: 30 per minute at most.` | Wait for the `Retry-After` header (seconds) |
| `503` | `The OCR service is unreachable. …` | Our side: retry later (re-signed) |
| `200` | receipt `failed` | One photo over 8 MB, or not JPEG/PNG/WebP, or unreadable: the others are still processed |

**Clocks:** keep the calling server on NTP. A request is accepted within 5 minutes of our clock, before or after;
beyond that every call fails with "expired".

## 5. Rotation, revocation, contact

- **Rotation:** ask for a new key. You receive it while the old one still works; switch, tell us, and we revoke
  the old one (agreed date, e.g. within 7 days). Keys don't expire by themselves.
- **Revocation:** immediate, from the next request on. Done on request, or at once if a secret may have leaked.
- **Lost or leaked secret:** it can't be shown again. Tell us: we create a new key and revoke the old one.
- **Contact:** **Abdallah Razid**, **abdallahrazid@gmail.com**. Give the call's time, `batch_id` and HTTP status. Never send
  the key or the secret.
