# scheduled-print

A self-contained Dockerized monthly cronjob for your NAS that prints a **dynamic, colorful 1-page Monthly Digest** directly to your network printer over **IPP / AirPrint** — keeping both your **black** and **tri-color (Cyan, Magenta, Yellow)** printhead nozzles flowing every month while giving you something genuinely useful on the page.

## What Gets Printed Each Month

Every printed US Letter (or A4) sheet fits cleanly onto **one single page**:

1. **Colorful Top Ribbon & Header** — Vibrant CMYK accent bar, upcoming month & year banner, and color-coded calendar legend pills.
2. **Coming Month Calendar Grid** — Full monthly calendar with color-coded event pills (solid vivid pills for highlighted feeds, tinted pills with crisp black text for regular events, automatic multi-day spanning, and graceful `+N more` overflow).
3. **Upcoming Month Highlights** — Curated cards spotlighting key upcoming events, trips, holidays, and birthdays.
4. **Last Month in Review** — Chronological multi-column recap of last month's events with summary chips (total events, active days, busiest day).
5. **Subtle CMYK + RGB Nozzle-Care Strip** — Stepped 100% / 60% / 25% swatches for Cyan, Magenta, Yellow, Red, Green, Blue, and Black plus fine vector nozzle-exercise hairlines so every ink channel stays healthy even during quiet calendar months.

## Key Features

- **Driverless Network Printing (IPP / AirPrint / Mopria)** — Talks directly to your printer over `ipp://` or `ipps://` with zero local printer drivers or CUPS daemon required.
- **Automatic Format Negotiation** — Queries your printer's capabilities and automatically selects the best supported format:
  1. `application/pdf` (native vector PDF)
  2. `image/pwg-raster` (300 DPI sRGB PWG Raster via Ghostscript)
  3. `image/jpeg` (300 DPI JPEG via Poppler)
- **Full ICS / iCal Support** — Supports multiple `https://`, `http://`, `webcal://`, or local `.ics` feeds, expanding recurring events (`RRULE`, `EXDATE`, `RECURRENCE-ID`) in your local timezone.
- **Resilient for Home Printers** — Automatically retries if your printer is asleep or temporarily unreachable, archives each month's PDF to `./output/`, and continues printing even if one calendar feed is temporarily offline.
- **Built-In Web UI (`http://<NAS_IP>:8080`)** — Inspect past job history (with downloadable PDF/HTML archives), check live printer status & ink levels, preview upcoming pages in your browser, view/edit `config.yaml` with instant validation & live scheduler reload, and manually trigger a print or dry-run on demand.
- **NAS-Ready Multi-Arch Docker** — Built on `python:3.12-slim-bookworm` (works on both `amd64` and `arm64` NAS systems like Synology, QNAP, TrueNAS, Unraid, and Raspberry Pi).

---

## Quick Start (NAS / Docker Compose)

### 1. Start the container (prebuilt multi-arch image for amd64 & arm64)

```bash
mkdir -p config output
docker compose pull
docker compose up -d
```

On first boot, `scheduled-print` automatically creates a starter `/config/config.yaml` (with no printer set yet). Open **`http://<NAS_IP>:8080`** in your browser and go to **Configuration** to:
- Set and test your network printer's IPP URI
- Pick your monthly schedule day, time, and timezone
- Add your calendar feeds (or connect your private Google Calendar via OAuth 2.0)

> **Building locally instead of pulling from GHCR?** Uncomment `build: .` in [docker-compose.yml](docker-compose.yml) and run `docker compose up -d --build`.
>
> **Keeping private calendar URLs out of `config.yaml`:** You can reference environment variables like `${PERSONAL_ICS_URL}` in `config/config.yaml`, put the secret URL in a `.env` file alongside `docker-compose.yml`, and uncomment the variable under `environment:` in `docker-compose.yml`.

### 2. Optional CLI checks (no paper used)

```bash
# Probe an IP directly to check capabilities & ink levels
docker compose exec scheduled-print scheduled-print check-printer --uri ipp://192.168.1.50:631/ipp/print

# Inspect parsed events for last month & coming month
docker compose exec scheduled-print scheduled-print check-calendars

# Render a preview PDF to ./output/preview.pdf (does not print)
docker compose exec scheduled-print scheduled-print preview --demo -o /data/output/preview.pdf
```

### 3. Send a test print

Either click **Print Now** in the Web UI (`http://<NAS_IP>:8080`), or run:

```bash
docker compose exec scheduled-print scheduled-print run
```

By default, the container runs both the Web UI on port `8080` and the monthly cron scheduler in the background at **9:00 AM on the 1st of every month** (`cron: "0 9 1 * *"`). If you want the headless scheduler without the Web UI, override the command with `scheduled-print daemon`.

---

## Finding Your Printer's IPP URI

Give your printer a static IP / DHCP reservation in your router, then try the standard IPP path for your brand:

| Brand | Common IPP URI |
| --- | --- |
| HP, Canon, Brother, Epson (AirPrint / IPP Everywhere) | `ipp://<PRINTER_IP>:631/ipp/print` |
| Encrypted IPP / AirPrint | `ipps://<PRINTER_IP>:631/ipp/print` |
| Older Canon / Epson models | `ipp://<PRINTER_IP>:631/ipp/printer` |
| Older Brother models | `ipp://<PRINTER_IP>:631/ipp` |

Confirm the right URI with `scheduled-print check-printer --uri <URI>` — if it responds with your printer's make/model, state, and supported formats, you're good to go!

---

## Connecting Private & Public Calendars

You can manage all calendar feeds directly inside the Web UI (**Configuration → Calendar Feeds**):

- **Google Calendar (Personal — simplest, no Google Cloud setup):** Even if your calendar is completely private, open Google Calendar on the web → Settings → select your calendar → **Integrate calendar** → copy **Secret address in iCal format** (`https://calendar.google.com/calendar/ical/.../private-.../basic.ics`) and paste it as an **ICS / iCal URL** feed.
- **Google Calendar (Full OAuth 2.0 Sign-In — required for Google Workspace or if you prefer login over secret URLs):**
  1. In [Google Cloud Console](https://console.cloud.google.com/), create a free project and enable the **Google Calendar API**.
  2. Under *Google Auth Platform → Audience*, choose **External** (stay in *Testing* mode — no verification required) and add your Gmail address as a **Test user**.
  3. Create a **Web application** OAuth Client ID and add the exact **Authorized Redirect URI** shown in the Web UI (e.g. `http://<NAS_IP>:8080/api/auth/google/callback`).
  4. Paste the Client ID & Client Secret in **Configuration → Private Google Calendar Sign-In**, click **Save Credentials & Connect Google Account**, sign in once, and click **Load My Google Calendars** to add your private calendars with 1 click. Refresh tokens are stored in `./output/google_tokens.json` and refreshed automatically every month.
- **Private Authenticated ICS / CalDAV (Nextcloud, Synology Calendar, Fastmail, Radicale):** Add an **ICS / iCal URL** feed and expand **Private ICS Authentication** to provide HTTP Basic Auth credentials or a Bearer Token.
- **Apple iCloud Calendar:** Open Calendar on iCloud.com or macOS → click the Share icon next to a calendar → turn on **Public Calendar** → copy the `webcal://...` link (`scheduled-print` converts `webcal://` to `https://` automatically).
- **Outlook / Microsoft 365:** Settings → Calendar → Shared calendars → Publish a calendar → copy the **ICS** link.
- **Public Holidays:** Google provides free public `.ics` holiday feeds (example included commented out in `config.example.yaml`).

---

## Running via NAS Task Scheduler Instead of a Long-Running Container

If you prefer not to keep a container running 24/7 (e.g. Synology **Control Panel → Task Scheduler**), schedule a monthly task that runs a one-shot container and removes it afterward:

```bash
docker compose -f /volume1/docker/scheduled-print/docker-compose.yml run --rm scheduled-print scheduled-print run
```

---

## CLI Reference

| Command | Description |
| --- | --- |
| `scheduled-print serve [--host 0.0.0.0] [--port 8080] [--demo]` | Start the Web UI dashboard + background monthly cron scheduler (default Docker command) |
| `scheduled-print daemon` | Start the headless monthly cron scheduler without the Web UI |
| `scheduled-print run [--month YYYY-MM] [--dry-run] [--demo]` | Generate and print the monthly page immediately |
| `scheduled-print preview [-o FILE] [-f pdf\|html\|jpeg] [--month YYYY-MM] [--demo]` | Render a local preview without printing |
| `scheduled-print check-printer [--uri URI]` | Query printer capabilities, supported formats, and ink levels via IPP |
| `scheduled-print check-calendars [--month YYYY-MM] [--demo]` | Fetch ICS feeds and print a text summary of upcoming & recap events |

---

## Running Tests

Run the full unit test suite directly inside Docker (no local Python installation needed):

```bash
docker build --target test .
```

## License

MIT — see [LICENSE](LICENSE).
