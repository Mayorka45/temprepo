# reçu mobile app: installing it on phones

Version 1.1 · 2026-12-25 · for Munisys IT and employees. The API itself is described in API_INTEGRATION.md.


reçu runs on phones as an **installable web app**: an icon on the home screen that opens reçu full screen, with
the camera to photograph receipts. It works on iPhone and Android, needs no app store, and updates itself: every
improvement installed on the server is on every phone at the next opening.

```
phone: reçu icon ──HTTPS──▶ reçu on your server (reading, database, expense sheet)
       (screen + camera only; nothing is stored on the phone except the sign-in)
```

## C1. Requirements

| | |
|---|---|
| reçu's web app installed on your server | Not part of this package: the reçu web app is delivered separately, with its own images |
| An HTTPS address with a valid certificate | e.g. `https://recu.munisys.example`. Phones only install apps, and only allow the camera, on HTTPS. A self-signed certificate does not work. |
| Reachable from the phones | From the internet, or through the company VPN / Wi-Fi if reçu stays internal |
| Phones | iPhone with iOS 16.4+ (Safari), Android 9+ (Chrome or Samsung Internet) |

## C2. Three ways to put the icon on phones

| Way | For whom | What the employee does |
|---|---|---|
| **1. Configuration profile** (`recu-app.mobileconfig` (in the package next to this file)) | iPhone / iPad | Opens a link or scans a QR code, taps **Allow**, then **Settings → Profile downloaded → Install**. The reçu icon appears. |
| **2. Install from the browser** | iPhone and Android | Opens reçu's address once and adds it to the home screen (C3) |
| **3. Pushed by your phone management (MDM)** | Company-managed phones | Nothing: the icon appears by itself |

### Preparing the iPhone profile (IT, once)

1. In `recu-app.mobileconfig` (in the package next to this file), replace `https://recu.example.com/` with reçu's real address.
2. Optional, a custom icon: add, inside the inner `<dict>`, `<key>Icon</key><data>…</data>` with a 180×180 PNG of
   the logo encoded in base64 (`base64 -w0 icon.png`). Without it, iOS draws an icon from the page.
3. Optional, no "Unverified" label: sign the profile with the company's certificate
   (`openssl smime -sign -signer cert.pem -inkey key.pem -certfile chain.pem -nodetach -outform der -in recu-app.mobileconfig -out recu-app-signed.mobileconfig`).
4. Publish it on reçu's server or the intranet, served with `Content-Type: application/x-apple-aspen-config`, and
   send employees the link or a QR code of it (`qrencode -o recu-profile.png https://…/recu-app.mobileconfig`).

The profile only adds the icon. It gives no control over the phone and the employee can remove it at any time
(Settings → General → VPN & Device Management).

### Company-managed phones (MDM)

| Platform | Setting in your MDM (Intune, Jamf, Workspace ONE…) |
|---|---|
| iPhone / iPad | A **Web Clip** payload: label `reçu`, URL = reçu's address, full screen on (or upload `recu-app.mobileconfig` (in the package next to this file)) |
| Android Enterprise | A **managed web app** (Managed Google Play → Web apps): title `reçu`, URL = reçu's address, display "Full screen" |

## C3. Installing from the browser (employees)

Send employees reçu's address, or a QR code of it.

**iPhone (Safari):**
1. Open the address in **Safari** (not another browser).
2. Tap the **Share** button (square with an arrow) → **Add to Home Screen** → **Add**.

**Android (Chrome):**
1. Open the address in **Chrome**.
2. Tap **Install** in the banner, or the **⋮** menu → **Install app** (or **Add to Home screen**) → **Install**.

Then, on both: open reçu from the icon, sign in once, allow the camera when asked, and photograph receipts.

## C4. Questions

| Question | Answer |
|---|---|
| Is it in the App Store / Play Store? | No: it installs from reçu's address. A store version can be packaged from the same code later; for iPhone it needs an Apple Developer account (99 USD per year). |
| Does it work offline? | No: receipts are read on the server, so the phone needs a connection when scanning. |
| How is it updated? | Nothing to do on phones: it is the server's version that opens. |
| What does it store on the phone? | Only the sign-in session. Photos are sent to reçu's server and kept there. |
| The camera doesn't open | The address must be HTTPS with a valid certificate, and the camera allowed for reçu in the phone's settings. |

---
