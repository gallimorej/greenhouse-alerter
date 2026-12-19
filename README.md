# Greenhouse Alerter

Greenhouse Alerter keeps a greenhouse cool. It reads a SensorPush sensor and switches the fans on and off through IFTTT Webhooks, based on temperature thresholds, active hours and an hourly air-circulation cycle.

## Architecture

```
Cloud Scheduler "greenhouse-tick" (every minute, OIDC as greenhouse-scheduler)
      │  POST /tasks/tick
      ▼
greenhouse-worker   Cloud Run, private; only the scheduler may invoke it; one instance, one request at a time
      │ reads/writes                         │ the only caller of IFTTT
      ▼                                      ▼
Firestore "greenhouse"                    SensorPush API, IFTTT Webhooks
  config/settings   controller/state   controller/status   config/override   events/*
      ▲
greenhouse-admin    Cloud Run behind IAP; status, kill switch, reconcile, sensor linking
```

- **Decision rules:** `src/greenhouse/controller.py`, a pure function covering thresholds with hysteresis, active hours (fixed times or sunrise and sunset, see [Active hours](#active-hours)), the hourly cycle, stale readings, the startup baseline and manual overrides.
- **Switches:** the dashboard has four.
  - **Season:** pausing it sends nothing, leaves the fans as they are, skips the sensor, and snoozes every alert (`alerts.py`).
  - **Hourly cycle:** on or off.
  - **Temperature control:** on or off. With it off, cycles run without waiting for a first reading, and a stale or missing sensor doesn't alert.
  - **Commands:** live or shadow. Shadow is the emergency stop.
- **Command safety:** `actuation.py` handles the lease, generations, the pre-dispatch guard and reconcile. A tick that has lost its lease or outlived its budget can't send, and flipping the kill switch stops even a tick already in flight.
- **Persistence:** `store.py` runs every transition in one transaction, on Firestore in production and in memory in tests.
- **SensorPush limit:** SensorPush asks for no more than one API request a minute, so both services share one call in any rolling 60 seconds (`sensorpush/budget`), and each granted call is a single HTTP attempt. The worker fetches a sample every 3 minutes and reuses it in between; admin pages get the gap between fetches, cache the sensor and gateway lists, and confirming a sensor link reuses its test reading. Logins aren't counted: two requests per service every 30 minutes, or sooner when SensorPush rejects an expired token. The rejected request isn't repeated; it waits for the next granted call.
- **Failure handling:** a sensor failure leaves the fans as they are and raises an email alert (`terraform/monitoring.tf`).
- **Observability:** every tick that completes writes one structured log line (an unexpected exception ends the tick with Cloud Run's error log instead, which the worker-errors alert counts). Log-based metrics built on those lines drive the alerts and the **Greenhouse** Cloud Monitoring dashboard (`terraform/dashboard.tf`; `terraform output dashboard_url`), which charts temperature, successful and stale ticks, IFTTT failures, worker errors, latency and open alerts.
- **Retention:** audit events expire after 90 days through a Firestore TTL policy (set up in the bootstrap).

New deployments start in **shadow mode**: decisions are computed and logged, but no commands are sent until **Send commands** is pressed on the admin page.

## Active hours

Temperature control runs only inside the active hours; the air-circulation cycle runs around the clock regardless. Each end of the active hours is set on its own in Admin → **Settings**:

| End | Choices |
| --- | --- |
| Start | a fixed local time, or sunrise |
| Stop | a fixed local time, or sunset |

So sunrise → sunset, sunrise → 22:00, 06:00 → sunset and 06:00 → 22:00 are all possible. Times are in the configured time zone.

- **Start inclusive, stop exclusive.** With 06:00 → 22:00, 06:00 is the first active minute and 21:59 the last. The sunrise minute is active; the sunset minute is not.
- **Overnight.** If the stop is earlier than the start on a given day, the hours run overnight to the next day's stop, as a fixed 20:00 → 04:00 always has. This also applies when a sun time crosses a fixed one: 18:00 → sunset in winter runs from 18:00 to the next day's sunset. The Settings page shows the hours that start today with the saved settings.
- **Location.** Sunrise and sunset need the greenhouse's latitude and longitude in decimal degrees (north and east positive, so the Americas have a negative longitude). Settings can't be saved with a sun time and no location.
- **Where sun times come from.** `src/greenhouse/sun.py` calculates them on the worker from the date and location: the sun's position from the [NOAA Solar Calculator equations](https://gml.noaa.gov/grad/solcalc/calcdetails.html), followed through the day to find when it crosses the horizon, rounded to the minute. They are within about a minute of published tables at mid-latitudes, and a few minutes on the days polar day starts or ends; hills and trees on the horizon aren't modeled. Nothing is fetched or cached, so there is no outage or stale-data case.
- **Two in a day.** Around the start or end of polar day a date can have two sunsets or two sunrises. The start is the day's first sunrise; the stop is the first sunset at or after the start.
- **No sunrise or sunset that day** (polar day or night, or a failed calculation). That end uses its fixed time for the day as a fallback, which is why the time fields stay filled in when a sun time is chosen. The dashboard shows a warning, and the tick's log line carries it in `window_notes`. If the fallback is what makes the hours run overnight, the warning says that too.
- **Same minute.** If the two ends come out at the same minute on some day, there are no active hours that day, and the dashboard says so. Equal fixed times can't be saved.
- **Daylight saving.** Two fixed times are compared on the wall clock, as before, and are reported as configured (`window_wall_clock` is true in the log line). With a sun time, the hours are exact instants: a sun time moves by the hour with the clocks, a fixed time means its first occurrence in a repeated hour, and one that falls in a skipped hour moves forward by the gap.
- **What the last tick used.** The dashboard's Desired card and `controller/status.active_window` show the start and stop the last tick resolved, with their dates and whether each came from a fixed time, sunrise or sunset. The tick's log line has the same in `window_start`, `window_end`, `window_start_source` and `window_end_source`.

The settings live in the `controller` map of `config/settings`. Documents saved before the sources existed have neither source and load as fixed times.

```json
{
  "controller": {
    "timezone": "America/New_York",
    "active_start_source": "sunrise",
    "active_start": "06:00",
    "active_end_source": "fixed",
    "active_end": "22:00",
    "latitude": 38.9072,
    "longitude": -77.0369
  }
}
```

`active_start_source` is `fixed` or `sunrise`; `active_end_source` is `fixed` or `sunset`. Here control starts at sunrise (06:00 only on a day without one) and stops at 22:00.
## Dependencies

### Accounts and hardware

- **SensorPush:** a sensor and a gateway on one SensorPush account. The cloud API only has readings that a gateway has uploaded.
- **IFTTT:** an account with the [Webhooks service](https://ifttt.com/maker_webhooks) connected, and two applets on the **Receive a web request** trigger, one per event: `start_greenhouse_fans` and `stop_greenhouse_fans` (the defaults; the names are editable in the admin settings). Each applet must set the fan switch on or off, not toggle it. Don't use the "with a JSON payload" trigger: it listens on a different URL, and the worker sends a POST with no body.
- **Google Cloud:** a project with billing enabled.
- **GitHub:** this repository. Its Actions workflow runs the checks and deploys.

### Tools

- Python 3.12 or later.
- The Google Cloud SDK (`gcloud`). The Firestore emulator, used by some tests, also needs Java 25 or later.
- Terraform 1.9 or later (CI pins 1.16.6).
- Docker, only if you want to build the image locally. CI builds the deployed image.

### Python libraries

Runtime (`requirements.in`):

| Library | Used for |
|---|---|
| `requests` | Calls to the SensorPush and IFTTT APIs. Both are called directly; there is no client library for either. |
| `google-auth` | Verifying the Scheduler's OIDC token and the IAP token |
| `google-cloud-firestore` | Settings, controller state and audit events |
| `google-cloud-secret-manager` | Reading secrets at startup |
| `flask`, `flask-wtf` | The worker endpoint and the admin pages, with CSRF protection |
| `gunicorn` | The web server in the container |

Development (`requirements-dev.in`): `pytest`, `responses` (fake HTTP in tests) and `pip-audit`.

`requirements.txt` and `requirements-dev.txt` pin every package with hashes; see [Updating dependencies](#updating-dependencies).

## Google Cloud services

| Service | What it does here |
|---|---|
| Cloud Run | Runs `greenhouse-worker` and `greenhouse-admin` from one image |
| Cloud Scheduler | Calls the worker every minute (`greenhouse-tick`) |
| Firestore | The `greenhouse` database: settings, controller state, audit events |
| Secret Manager | SensorPush credentials, the IFTTT key and the Flask signing key |
| Identity-Aware Proxy | Google sign-in in front of the admin service |
| Cloud Logging and Monitoring | Log-based metrics, alert policies, the email channel, the dashboard, and the season-pause snoozes |
| Artifact Registry | The container image repository |
| Cloud Storage | Terraform state |
| IAM and Workload Identity Federation | One service account each for the worker, the admin service, the scheduler and deploys; keyless deploys from GitHub Actions |
| Cloud Billing budgets | A monthly budget with email alerts ($10 by default) |

The bootstrap enables the APIs these need.

## Configuration

### Secrets

Held in Secret Manager. Terraform creates the containers only; values are added with `gcloud`, so they never reach Terraform state. Each service reads the latest version of its secrets once, at startup.

| Secret | Value | Read by |
|---|---|---|
| `SENSORPUSH_USER` | SensorPush account email | worker, admin |
| `SENSORPUSH_PASSWORD` | SensorPush account password | worker, admin |
| `IFTTT_KEY` | The Webhooks key (IFTTT → Webhooks → Documentation) | worker |
| `FLASK_SECRET_KEY` | A random signing key for admin sessions and CSRF tokens | admin |

### Bootstrap variables

`terraform/bootstrap/terraform.tfvars` (gitignored) sets `admin_email` and `billing_account_id`. The other variables, including the project, region and monthly budget, have defaults in `terraform/bootstrap/variables.tf`.

### GitHub repository variables

`GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_DEPLOY_SERVICE_ACCOUNT`, `GCP_NOTIFICATION_CHANNEL` and `ADMIN_EMAILS`. The first three come from bootstrap outputs; [the bootstrap README](terraform/bootstrap/README.md#github) has the commands.

`ADMIN_EMAILS` is the app's own allowlist, checked after IAP, and must include the bootstrap's `admin_email`. Adding an address to it doesn't by itself let that person in: they also need the IAP role (`roles/iap.httpsResourceAccessor`, which the bootstrap grants to `admin_email` only) and, while the OAuth app is External and in testing, a place on its test-user list.

### Settings

Edited on the admin **Settings** page and stored in Firestore (`config/settings`). Changes take effect at the next tick, with no deploy.

| Setting | Default |
|---|---|
| Fans on above | 100 °F |
| Fans off below (in between, they stay as they are) | 90 °F |
| Time zone | `America/New_York` |
| Active hours for temperature control (cycles run at any hour) | 06:00 to 23:00, fixed times. The start can follow sunrise and the stop can follow sunset instead; see [Active hours](#active-hours). |
| Greenhouse latitude and longitude | not set; needed only for sunrise or sunset |
| Air-circulation cycle | every 60 minutes, at :05, for 2 minutes |
| A reading is stale after | 20 minutes |
| Fetch a new reading every | 3 minutes |
| Resend the current state every | 30 minutes |
| IFTTT events | `start_greenhouse_fans`, `stop_greenhouse_fans` |

The four switches and the linked sensor are set from the dashboard and the **Sensors** page.

### Service environment

Terraform sets every environment variable the services need (`terraform/run.tf`); none are edited by hand. A service that is missing one fails at startup.

## Set up

The Terraform and the CI workflow are written for the `greenhouse-alerter` project, so there are two cases.

### This deployment

It is already set up: the bootstrap was applied on 2026-10-18, its state is in the `greenhouse-alerter-tfstate` bucket, all four secrets have values, and the GitHub variables are set. Nothing is needed before a deploy.

- To change the bootstrap, run `terraform plan` and `terraform apply` from `terraform/bootstrap/` (see "Applying changes" in [its README](terraform/bootstrap/README.md)).
- Don't add a secret version unless you mean to change the credential. The services read the latest version at their next start.

### A new project

This isn't a turnkey install. The steps below include editing the Terraform and the workflow, and they haven't been run end to end on a second project.

Work in a fork or a separate repository, not this one: the deploy trust is pinned to one repository's numeric ID, and this repository's variables belong to the existing deployment. In the commands below, `PROJECT` stands for the new project's ID and `OWNER/REPO` for the new repository. The commands in the bootstrap README name `greenhouse-alerter` and set variables on whichever repository the checkout points at; don't copy them unchanged.

1. Set up SensorPush and IFTTT as described under [Accounts and hardware](#accounts-and-hardware).
2. Point the code at the new project:
   - `terraform/bootstrap/variables.tf`: the defaults for `project_id`, `project_number` and `github_repository_id`. Get the new repository's ID with `gh api repos/OWNER/REPO --jq .id`.
   - `terraform/variables.tf`: the defaults for `project_id` and `project_number`.
   - `terraform/bootstrap/backend.tf` and `terraform/versions.tf`: the state bucket, `PROJECT-tfstate`. The bootstrap derives the bucket's name from the project ID.
   - `.github/workflows/ci.yml`: `PROJECT_ID` and `IMAGE`.
3. Remove the `import` block from `terraform/bootstrap/secrets.tf`. It adopts three secrets that exist only in the original project; without it, Terraform creates all four containers.
4. Give Terraform credentials for an owner of the project. Being signed in to `gcloud` isn't enough: either run `gcloud auth application-default login`, or run `export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)"` in the shell that runs Terraform.
5. Fill in the bootstrap variables, apply with local state, then move the state into the bucket the apply created:

   ```sh
   cd terraform/bootstrap
   cp terraform.tfvars.example terraform.tfvars   # fill in admin_email and billing_account_id
   mv backend.tf backend.tf.next
   terraform init
   terraform plan
   terraform apply
   mv backend.tf.next backend.tf
   terraform init -migrate-state
   terraform plan    # expect "No changes"
   ```

6. Add a first value to each secret that has none. For `SENSORPUSH_USER`, `SENSORPUSH_PASSWORD` and `IFTTT_KEY` in turn, check for an existing version, then read the value from a prompt so it stays out of the shell history:

   ```sh
   NAME=SENSORPUSH_USER    # then SENSORPUSH_PASSWORD, then IFTTT_KEY
   gcloud secrets versions list "$NAME" --project PROJECT
   read -rs VALUE
   printf %s "$VALUE" | gcloud secrets versions add "$NAME" --data-file=- --project PROJECT
   unset VALUE
   ```

   Generate `FLASK_SECRET_KEY`:

   ```sh
   openssl rand -base64 48 | tr -d '\n' | \
     gcloud secrets versions add FLASK_SECRET_KEY --data-file=- --project PROJECT
   ```

7. Create the IAP service agent, which the main configuration grants access to the admin service:

   ```sh
   gcloud beta services identity create --service=iap.googleapis.com --project PROJECT
   ```

   Then, if the project has no organization, do the Console step in [the bootstrap README](terraform/bootstrap/README.md#manual-console-step-no-api-exists-for-it) and check it with `gcloud iap settings get --project PROJECT --resource-type=iap_web`.
8. Set the [GitHub repository variables](#github-repository-variables) on the new repository, from `terraform/bootstrap/`:

   ```sh
   for v in workload_identity_provider:GCP_WORKLOAD_IDENTITY_PROVIDER \
            deploy_service_account:GCP_DEPLOY_SERVICE_ACCOUNT \
            admin_notification_channel:GCP_NOTIFICATION_CHANNEL; do
     gh variable set "${v#*:}" --repo OWNER/REPO --body "$(terraform output -raw "${v%%:*}")"
   done
   gh variable set ADMIN_EMAILS --repo OWNER/REPO --body "you@example.com"
   ```

9. Push to `main` of `OWNER/REPO` (check `git remote -v` first). CI deploys both services, the scheduler job, the alerts and the dashboard.
10. Follow [Go live](#go-live), adding `--project PROJECT` to its `gcloud` command.

## Development

Requires Python 3.12+.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements.txt -r requirements-dev.txt
python -m pytest
```

On Apple Silicon, if the terminal runs under Rosetta, create and run the venv with `arch -arm64` so native wheels install.

The worker tests also run against the Firestore emulator when `FIRESTORE_EMULATOR_HOST` is set (CI does this):

```sh
gcloud emulators firestore start --host-port=127.0.0.1:8085 &
FIRESTORE_EMULATOR_HOST=127.0.0.1:8085 python -m pytest src/tests/test_worker.py src/tests/test_store.py
```

### Updating dependencies

Edit `requirements.in` or `requirements-dev.in`, then regenerate the pinned, hashed files with pip-tools:

```sh
pip-compile --generate-hashes --strip-extras --allow-unsafe -o requirements.txt requirements.in
pip-compile --generate-hashes --strip-extras --allow-unsafe -o requirements-dev.txt requirements-dev.in
```

## Deploy

- `terraform/bootstrap/` holds the one-time privileged setup, applied by a project owner (see its README).
- `terraform/` holds the services, the scheduler job and the alerts. CI applies it on every push to `main`: it builds the image, pushes it, and deploys it by digest. It authenticates keyless, through Workload Identity Federation. The deploy job stays skipped until the bootstrap's repository variables are set.

In the workflow (`.github/workflows/ci.yml`), the `deploy` job runs on a push to `main`, after the `test`, `firestore`, `image` and `terraform` jobs pass. It deploys to the GitHub `production` environment. Whether a deploy waits for approval is a setting on that environment; as of 2026-12-13 it has no protection rules, so merging to `main` deploys.

To find the admin address from a fresh checkout:

```sh
terraform -chdir=terraform init
terraform -chdir=terraform output admin_url
```

To roll back, first stop automation with the [Rollback](#rollback-stop-automation-and-run-the-fans-by-hand) runbook, then redeploy an earlier image digest as described in [Resume](#resume). Redeploying alone doesn't change the saved switches, so commands stay live if they were.

## Runbooks

### Go live
1. Deploy. Fan control starts disabled, in shadow mode.
2. Check admin access: open the admin URL in a private window and sign in with the admin account; it should load. A Google account that isn't allowed should get 403. This is also the first check of the IAP token audience; if the admin account gets 403 too, fix the audience before going on.
3. Add the sensor to the SensorPush account in the SensorPush app, within range of a gateway.
4. Admin → **Sensors** → **Link…**, check the live reading, then **Confirm**.
5. Watch the shadow decisions on the Status page for at least a day. Check that both IFTTT applets set the switch on or off (rather than toggling it).

Steps 3–5 can wait if you only need the hourly cycle: turn **Temperature control** off, check the applets, then **Send commands**. Cycles start at the next :05 with no sensor linked.
6. **Send commands**, then force-run the job (`gcloud scheduler jobs run greenhouse-tick --location us-east1`) and confirm the event and the fans.

### Rollback: stop automation and run the fans by hand
1. Pause the job: `gcloud scheduler jobs pause greenhouse-tick --location us-east1` (and set `tick_paused = true` in Terraform so the next deploy doesn't resume it).
2. Admin → **Emergency stop (shadow mode)**. Any tick already in flight sees this at its pre-dispatch guard.
3. Wait 90 seconds (request timeout plus lease lifetime).
4. Admin → **Reconcile**. This invalidates in-flight work and marks the fan state uncertain.
5. Run the fans by hand in IFTTT or the switch app.

### Resume
1. Deploy the fix, or redeploy the previous image digest. Fan control is still disabled.
2. Force-run the job and check the shadow decision on the Status page.
3. Confirm the "Fan state uncertain" banner is showing. While it's set, the first eligible tick resends the desired state.
4. **Send commands**, resume the job, and confirm the first command and the fans' physical state.

### Off-season
1. Admin → **Pause for the season**. Nothing is sent from the next tick (or from one already in flight), the fans stay as they are, and every alert is snoozed (Monitoring → Alerting → Snoozes: `greenhouse-season-pause`). If the page says alerts aren't silenced yet, the worker retries every minute, or press **Fix alerts now**.
2. Turn the fans off by hand if you want them off.
3. When the plants are back: **Resume control**. The snooze ends, and the next tick sends the desired state even if the same command went out recently, since the fans may have been changed by hand.

The worker still runs every minute while paused. Pausing is different from the emergency stop, which keeps reading the sensor and alerting.

### Swap a sensor
Add the new sensor in the SensorPush app, then Admin → **Sensors** → **Link…** → **Confirm**. No deploy is needed.

## License

This project is licensed under the MIT License - see the [LICENSE.md](LICENSE.md) file for details
