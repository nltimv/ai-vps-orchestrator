# Running on RunPod Serverless

aivo runs every creation on RunPod Serverless. You pay per second while a GPU works on a creation
(plus a short wait for a next one), and nothing while nobody creates anything.

## How it works

**One queue endpoint per GPU size, on several GPUs.** aivo has three *queue-based* RunPod endpoints,
named `aivo-<deployment>-24gb`, `-48gb` and `-80gb`. Each lists several GPU pools, best value first, and
RunPod starts each worker on whichever of them has a GPU free:

| Size | GPUs | For |
|---|---|---|
| 24 GB | RTX 4090; RTX 3090, RTX A5000; RTX 5090 | Music, Draft pictures, quick edits, budget video, 18+ pictures |
| 48 GB | L40S, L40, RTX 6000 Ada; RTX A6000 | Text & posters, editing, quick video with sound |
| 80 GB+ | RTX PRO 6000 (96 GB); A100; H100 | Standard/Best pictures, cinematic video, High/Best |

Each creation goes to the smallest size that comfortably fits its engine (memory and RAM). Left out:
the L4 (slow), slices of a bigger GPU (MIG), and the A40 (RunPod gives it 50 GB of RAM, too little for
FLUX.2, LTX-2 and Wan). The sizes are in `backend/src/aivo/providers/runpod/sizes.py`.

aivo makes an endpoint the first time a creation needs its size, and keeps it: an endpoint without
running workers costs nothing, and RunPod keeps a worker prepared on a host for it, so later starts are
quicker. With three endpoints, all of them get FlashBoot (plans allow it on three).

**GPUs at the same time are shared by the sizes.** RunPod's account limit counts the max workers of all
endpoints together. aivo gives each size what its creations need, up to *GPUs at the same time*
(Settings → GPUs; set it to your account's limit, or less). Each size always allows at least one worker,
so its next creation starts a worker without the endpoint being changed first. That costs nothing while no
worker runs, but holds one of the limit per size: with three sizes and a limit of 10, one size gets at most
8 workers at once. Then, in order: workers busy on a creation and those kept ready, waiting creations (oldest
first), and idle workers. Six pictures in a row get six workers; a video after them gets one right away.
Changing an endpoint's worker count makes no new RunPod release. If RunPod refuses more workers (or sets
fewer than asked), aivo remembers its limit for an hour, and the GPUs page says so, with RunPod's reason on
the size that waits.

**Each worker is billed as the GPU it got.** The worker reports its GPU; aivo bills it at that GPU's
price, and shows it on the GPUs page. Estimates use the size's likely GPU (the first with stock).

**Endpoints change only when their settings do.** Changing an endpoint's GPU, data centers, image or
environment makes a new RunPod release, and its workers start over without the prepared host. So:
- an endpoint may use every data center in the allowed countries, whether it has stock right now or
  not. RunPod starts workers only where there's stock.
- it excludes the GPU types of its pools that the size doesn't use, from RunPod's full list.
- aivo sends only the settings that differ from the live endpoint. *Keep one ready* and the worker
  settings change no release.

A new aivo version changes the image, so each endpoint gets one new release after an upgrade.

**RunPod manages the workers.**
- A creation goes into its GPU size's queue as a RunPod job.
- RunPod starts a worker when a job waits, up to the size's share of *GPUs at the same time*.
  Each worker takes one job at a time.
- After a job, the worker waits *Keep a GPU waiting for a next creation* for another job. Then it stops.
- If a worker crashes, RunPod retries the job on another one.

**The job is only a ticket; everything else goes straight between the worker and aivo:**

| Step | What happens | Billed |
|---|---|---|
| Queue | aivo submits a job whose whole input is a ticket: aivo's address, the job id and a one-time token. | No |
| Start | RunPod starts a worker on a host that already has the worker image. It's the same image as aivo's own release. | Yes, from here |
| Fetch | The worker asks aivo for the job with the ticket. It gets the engine, the model files and where to get them, and the starting picture. | Yes |
| Models | The worker downloads the model files from Hugging Face. They stay on the worker's disk for its next job, or on your network volume. | Yes |
| Improve | A small language model on the same GPU details the description (*Improve my description*); aivo checks the result and keeps it, sealed, with the creation. | Yes |
| Create | ComfyUI makes the creation. The worker reports progress and log lines to aivo. | Yes |
| Deliver | The worker uploads each result to aivo over HTTPS. aivo encrypts it onto the media volume right away, and the worker deletes its copy. | Yes |
| Done | The worker tells aivo it's done; the ticket stops working. RunPod's record of the job holds only file names. | Yes, while it waits for a next job |

**Nothing personal is stored at RunPod.**
- RunPod's job system never sees a prompt, a picture or a result, so there's no size limit on results either.
- The endpoint settings hold no secrets, only aivo's deployment id and the GPU size.

**When no GPU is free.** RunPod's stock changes all the time; within a size, RunPod looks for a free GPU
in all of its pools. If no worker took the job within *Try a bigger GPU if none is free after* (default
5 min), aivo takes it out of that queue and puts it in the next bigger size's queue. Waiting in a queue
costs nothing. While a worker of that size is starting, aivo waits for it instead: a worker's first start
on a host downloads the whole worker image (several GB), which can take longer than 5 minutes.

**What it costs.** Each worker is billed from its start until it stops: its start-up, its jobs, the
waits between jobs, and the wait after the last one.
- **Spending** counts each worker that way.
- **Each creation** shows its share: the time since the worker's previous job ended (or since it started).

## Setup

1. **Create an API key** in the RunPod console (Credentials → API Keys). It can manage everything in
   your RunPod account, so keep it as secret as any cloud token.
   - **All** works.
   - A **Restricted** key must be allowed to create, change and delete Serverless endpoints *and
     their templates*, and to run jobs on endpoints it creates. A key that can create endpoints but not
     run jobs gets "403: you do not have permission to perform this action" from `api.runpod.ai`.
2. **Add credit.** RunPod is prepaid; with $0 balance, workers stop.
3. **Make aivo reachable for the workers.** They call `https://<your aivo>/api/v1/worker/...`.
   - Set `AIVO_PUBLIC_URL`, or `AIVO_WORKER_API_URL` if workers should use another address. It must be
     HTTPS with a public certificate.
   - Allow large request bodies on that path: up to the size of your longest video. With Helm and
     ingress-nginx, set `nginx.ingress.kubernetes.io/proxy-body-size: "4g"` (see `values.yaml`).
     The bundled frontend proxy already allows 4 GB there.
   - Only that path is used, and every call needs the job's ticket.
4. **Configure aivo.**
   - **Compose:** in `deploy/compose/.env`, set `AIVO_PROVIDER=runpod`, `AIVO_RUNPOD_API_KEY` and
     `AIVO_PUBLIC_URL`.
   - **Helm:** set `secrets.runpodApiKey` (or `AIVO_RUNPOD_API_KEY` in your existing Secret),
     `ingress.enabled` and `ingress.host`, or `publicUrl`. `provider: runpod` is the default.
5. Open **GPUs** in the dashboard. The options list the GPU sizes, their GPUs and likely prices. The
   first creation creates the first endpoint.
6. In **Settings → GPUs**, set *GPUs at the same time* to your RunPod account's worker limit (or less).

| Setting | Default | Meaning |
|---|---|---|
| `AIVO_RUNPOD_COUNTRIES` | NL, BE, DE, FR, CZ, RO, SE, NO, IS, FI, PL, ES, IT, AT, DK, IE, PT | Countries (ISO codes) where workers may run |
| `AIVO_RUNPOD_DATA_CENTERS` | – | Exact data centers, e.g. `EU-NL-1,EU-RO-1`. Overrides the countries |
| `AIVO_RUNPOD_GPU_TYPES` | all | Only these GPU types, e.g. `NVIDIA L40S,NVIDIA RTX A5000` |
| `AIVO_RUNPOD_GLOBAL_VOLUME_ID` | – | Keeps model files for every worker, in any data center (see below) |
| `AIVO_RUNPOD_NETWORK_VOLUME_ID` | – | Or: keeps them in one data center only (see below) |
| `AIVO_RUNPOD_DISK_GB` | 150 | Container disk for model files without a network volume |
| `AIVO_WORKER_API_URL` | `AIVO_PUBLIC_URL` | Where workers reach aivo |
| `AIVO_WORKER_IMAGE` | the release's `aivo-worker:<version>` | Pin another worker image |

In **Settings → GPUs**:

| Setting | Default | Meaning |
|---|---|---|
| GPUs at the same time | 10 | All sizes together: your RunPod account's limit, or less. Shared by the sizes as creations need them |
| Keep a GPU waiting for a next creation | 60 s | The endpoint's idle timeout: billed, but the next creation starts without a cold start |
| Try a bigger GPU if none is free after | 5 min | Moves a waiting job to the next bigger GPU size |
| Give up waiting for a free GPU after | 30 min | Then the creation fails with "No GPU became available" |
| Longest a single creation may take | 60 min | Per picture batch or video: a creation of 4 videos may take 4× as long. RunPod's execution timeout gets an extra 20 min for model downloads |
| Never use these GPU types | – | RunPod GPU type names: left out of every size |

**GPUs → Keep one ready 30 min** sets that GPU size's minimum workers to 1 for half an hour. One
worker then stays on, and is billed the whole time, so creations start without a cold start. It counts
toward *GPUs at the same time*.

RunPod's account limit on workers counts the *max workers* of all endpoints together; it starts at 5 and
grows with your balance (RunPod console). It counts every endpoint on the account, not only aivo's.
Endpoints from aivo versions before GPU sizes (one per GPU type) are removed once nothing runs on them,
freeing their share of the limit. RunPod deletes an endpoint only once its min and max workers are 0, so
aivo sets them to 0 first.

## Model files: download each time, or keep them on a volume

Without a volume, every new worker downloads its model files from Hugging Face. That's billed time: 1–10
minutes for the 20–55 GB a video engine or FLUX.2 [dev] needs. Hosts get anywhere from about 70 to 400 MB/s
per file. A worker that stays on between creations keeps its files, so a longer *Keep a GPU waiting for a
next creation* helps when you make several creations in a row.

A volume keeps them for later workers. RunPod has two kinds:

| | Global volume (recommended) | Network volume |
|---|---|---|
| Where workers run | any data center | only the volume's data center: fewer GPUs to choose from |
| Price | storage per GB, plus reads (a fraction of a cent to load a model) | $0.07/GB-month, sized up front |
| Setting | `AIVO_RUNPOD_GLOBAL_VOLUME_ID` | `AIVO_RUNPOD_NETWORK_VOLUME_ID` |

Use one or the other, not both: RunPod endpoints mount one kind.

**Global volume.**
1. In the RunPod console: Storage → New volume → Global volume. It grows by itself.
2. Set `AIVO_RUNPOD_GLOBAL_VOLUME_ID=<volume id>` (Helm: `runpod.globalVolumeId`). aivo updates its
   endpoints to mount it.

How it fills:
- The first worker that needs a file downloads it to its own disk as before and uses it right away.
- Meanwhile it copies the file onto the volume (about 260 MB/s, so a minute or two once per engine, billed).
  It finishes those copies before it stops.
- Every later worker, in any data center, copies the file from the volume to its own disk instead of
  downloading it. It reads 32 parts at once (about 400 MB/s), so Z-Image's 20 GB take under a minute.
- A global volume has no atomic rename, so a file only counts once a marker says it was copied whole. A
  worker that stopped halfway leaves nothing that's used.

Measured on RunPod (November 2026): a fresh worker read Z-Image's files in place from the volume at only
about 50 MB/s, slower than Hugging Face. That's why workers copy them first, in parallel. The workers
still need container disk for the files (`AIVO_RUNPOD_DISK_GB`).

**Network volume.**
1. Create a network volume in the RunPod console, in the data center you want (e.g. EU-NL-1). Size it
   for the engines you use, e.g. 200 GB ≈ $14/month.
2. Set `AIVO_RUNPOD_NETWORK_VOLUME_ID=<volume id>`.

Only model files are stored on a volume, never creations.

## Privacy and security

- **Creations and prompts never pass through RunPod's job system.** The worker fetches the prompt and
  starting picture from aivo, and uploads results to aivo. RunPod only holds the ticket (useless once
  the job ends) and the file names.
- **On the worker,** creations stay in memory (`/dev/shm`) where that is big enough, otherwise on the
  worker's temporary disk, and are deleted right after delivery. RunPod runs the GPU, so this
  trusts RunPod as much as any GPU provider.
- **Tickets.**
  - One per job; aivo stores only its SHA-256.
  - It opens only that job's `spec`, `inputs`, `prompt`, `progress`, `outputs`, `complete` and `fail`, and only
    while the job waits for or is with a worker.
  - It stops working when the job ends, is cancelled or moves to another GPU size.
  - A wrong ticket and an unknown job look the same (401).
  - An upload must match the checksum the worker sends with it.
- **Model files** come from Hugging Face. For gated models, aivo resolves a short-lived download link
  with its own token, so workers never hold the token.

## Troubleshooting

- **Show log.** Admins see a log button on their own creations, and on everyone's under GPUs →
  *Everyone's creations*. Galleries are private, so that list shows how creations ran, not what they show.
  The log has the worker's lines: model downloads, the job, the AI engine's output. The last 300 lines
  are kept with the creation.
- **A creation waits at "Starting a GPU".**
  - A worker is starting. Its first start on a host downloads the worker image, which can take several
    minutes; later starts are quicker. aivo waits for it (up to 30 minutes more).
  - No GPU of that size is free in the allowed data centers. After 5 minutes aivo tries the next size.
  - Allow more countries or data centers, or more GPU types (*Never use these GPU types*).
- **Creations wait although GPUs are free at RunPod**: all *GPUs at the same time* are busy. The GPUs
  page shows each size's share, and a note if RunPod allows fewer than the setting.
- **Every size's endpoint is at 0 max workers, and creations end at "waiting for a GPU"** (before this was
  fixed): the first worker's start took longer than *Try a bigger GPU if none is free after*. aivo moved the
  creation to the next size and lowered the old one to 0 workers, which stopped its starting worker, and so
  on for every size. aivo now waits while a worker starts, and each size always allows at least one worker.
- **A size's endpoint has 0 max workers and its creations wait**: RunPod allows no more workers on the
  account. The GPUs page shows RunPod's reason on that size. Usually other endpoints hold the limit:
  - endpoints outside aivo on the same RunPod account: lower their max workers, or raise the account's
    limit (it grows with your balance);
  - old aivo endpoints (one per GPU type) that couldn't be removed: their card says so. Set their max
    workers to 0 in the RunPod console, or delete them there.
  Once workers are free, the next sync (within a minute) gives the size its workers.
- **Workers start but nothing arrives in aivo.**
  - The worker can't reach `AIVO_PUBLIC_URL`. Check the endpoint's worker logs in the RunPod console
    (Serverless → `aivo-…` endpoint → Workers): look for "aivo unreachable" or "HTTP 401/413".
  - A 413 means the ingress refuses large uploads.
- **401 errors in the backend log about RunPod.** The API key is wrong.
- **403 "you do not have permission" when submitting a creation**, although endpoints get created: the key
  may not run jobs on the endpoints it creates. Use a key with *All* permissions, or widen it (see Setup).
- **"This account's plan allows 3 endpoints with FlashBoot"**: aivo turns FlashBoot (quicker cold starts) on
  for each GPU size's endpoint (three). If the plan allows fewer, or old endpoints still hold FlashBoot, it
  makes the next endpoints without it and remembers that; nothing to do.
- **"endpoint template names must be unique"**: RunPod never frees an endpoint's name, not even after the
  endpoint is deleted. aivo then gives the new endpoint a numbered name (`…-2`) and keeps it; nothing to do.
  Older aivo versions could also cut two long GPU type names to the same endpoint name, so the second one
  failed with this error (e.g. music on an RTX PRO 6000 MIG slice).
- **A creation fails with "most likely for running out of memory"**: aivo then tries the next bigger GPU
  size.
- **`aivo inventory`** lists this deployment's endpoints with their queue and workers.

## Limits

- Only NVIDIA GPUs: the worker image is built for CUDA.
- RunPod's API was implemented from its documentation (API v2, November 2026) and is tested against a
  simulated RunPod. Against RunPod itself (November 2026), these were tried: the GPU catalog, creating
  and deleting endpoints, submitting jobs and reading their status, and the worker image running
  every engine. The whole loop, with workers calling a deployed aivo back, hasn't been tried yet.
  Please report anything that behaves differently.
