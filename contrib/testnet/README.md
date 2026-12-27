# Public testnet kit (#13, SIP-0003)

Tools, configs and scripts for the public merged-mining testnet. The documents (participant guide, operator runbook,
pass-report template, design) are in the project repository, `necatgit/sedra-project`, directory `testnet/`.
**Running since 2026-11-27 10:00 UTC** (chain started from genesis on time): the Sedra team agreed on 2026-11-24 (SIP-0003 Q51); release `sedra-v0.2.0-testnet.1`
published as a pre-release 2026-11-25; start Tue 2026-12-01, announced by the Sedra team on 2026-11-26; the chain
started from genesis on 2026-11-27 10:00 UTC (same release and heights), so merged mining activates about 2026-12-01
([sedra-project#13](https://github.com/necatgit/sedra-project/issues/13#issuecomment-7192048626)).

| Path | What |
|---|---|
| `build_tools.sh` | builds the two tools below into `tools/target/release/` |
| `tools/` `sedra-testnet-miner` | native CPU miner over gRPC; `--sdm1` mines a block whose own coinbase carries a well-formed `SDM1` commitment (self-parent-ban test, SIP-0001 §4.5). Testnet and devnet only |
| `tools/` `sedra-testnet-monitor` | polls nodes and writes `nodes.csv`, `blocks.csv` (every block native or merged-mined, with its coinbase tag) and `agreement.csv` (does every node have the reference chain). Go sedrad nodes are asked through `sedractl://HOST:PORT`. With `--zkas NAME=grpc://HOST:PORT` it also follows the pool's private ZKas test chain (D11): `zkas.csv`, `zkas_blocks.csv`, and `shared_parents.csv` (a Sedra and a ZKas block from one Kaspa parent, matched by nonce: on both chains a merged block's nonce is the first 8 bytes of its parent's hash). `peers.csv`: per node and reading, inbound and outbound peers and how many are outside the project (not private or loopback, not `--own-peer IP`, not what `--own-host NAME` resolves to); outside peers only as keyed hashes (the key, `peer_salt`, stays in `--out`) and their user agents, never an IP. `recent_blocks.json` and, with `--zkas`, `zkas_recent_blocks.json`: the newest 12,000 blocks' parents, coinbase outputs and, for a merged block, the commitment its Kaspa parent's coinbase carries, as the payload has it: Sedra `SDM1` + base64url (SIP-0001 §4.2), ZKas `ZKM1` + hex (zkas-rusty `bound_commitment`), computed from the block's header and its chain's genesis (`--genesis`, `--zkas-genesis` for other networks); read back at start, so a restart keeps them. `--print HASH` prints one block's details (from the ZKas node with `--zkas`) and exits |
| `summary.py` | the monitor's CSVs as the numbers of the pass report |
| `status_page.py`, `status_assets/` | the public status page (SIP-0003 §4.4), in the puddlepool.com look with a TESTNET banner and a plain-language "What is this?" (the text of sedra-project `testnet/EXPLAINER.md`): static `index.html` + `status.json` from the monitor's CSVs (phase with countdowns to ban start and activation, DAA, difficulty, countdown to the announced start (`--start-time`) and estimated countdowns to ban start and activation, hashrate estimate, nodes with their software (`--software`, plus the version each node reports over RPC), a one-line role (`--about`) and agreement, native vs merged-mined counts per day and per tag, SIP-0003 criteria 1/2/3/8 live and 4-7 from the operator's `--criteria` file, proposed criterion 9 (ZKas in the same coinbase) live for the shared parents, a ZKas section when the monitor runs with `--zkas`, join links, and "Blocks found": the last 3 h, one row per piece of mining work, with the Sedra block, the ZKas block and the pool's Kaspa testnet-10 block from one share in one row (matched by the Kaspa parent; Kaspa blocks from `--pool-api`), counters that filter by kind with JavaScript; a Kaspa block's full hash links to the public Kaspa testnet-10 explorer, and every row links to `blocks.html`, the block view: for every listed row the Kaspa block (explorer and API links), the Sedra and ZKas blocks with the `SDM1`/`ZKM1` string exactly as it appears in the Kaspa coinbase payload, coinbase amounts (ours or not, never a script), a "How to check" guide, and a search over the last 24 h: `history/<UTC hour>.json` holds every row with a Kaspa parent, merged into what earlier runs wrote, older hours deleted (pushed in a second rsync with `--delete` for that folder only); `status_assets/blocks.js` fetches only the hour it needs. The pool's Kaspa blocks are read incrementally into the state, back to 30 min before the newest known one (until 2026-12-16 at most 2,000 entries per run, about 23 minutes of the 3 h window at 44,000 Kaspa blocks a day, so the Kaspa counts were too low)), "At the pool now" from `--pool-api` (connected miners, from the pool's `/miners/{addr}/performance`; the operator's own test miner shown as "our own test miner" and not as outside participation; a notice when merged mining is active but no miner is connected or no share came in for 10 minutes), and "Outside participation" (criterion 7): outside miners at the pool, outside addresses paid by Sedra blocks and outside nodes at the seeds, now, in the last 24 h and since each counter started, with the first time one was seen, counts only. What is ours comes from `--own FILE`, a private JSON of worker names, pool miner addresses and payout scripts (`status_assets/own.example.json`; with addresses the address decides, else the worker name) and `--own-worker` (default `operator`, `actcheck`, `testminer`, `noaux`, `diag`, each also with a `b` suffix). "Last 24 h" counts come from one-minute buckets in the state file, not from a tail read. No payout scripts or miner addresses, no node errors. Works without JavaScript. With it, `reports.py` writes a plain-language **12-hour report** at 00:00 and 12:00 UTC (`reports/YYYY-MM-DD-HH.html` and `.json`, named after the period's end, plus `reports/index.html`; back-filled from the chain start; a phase stepper and the latest report on the main page); `--pool-api` and `--pool-id` add the pool's accepted and rejected shares (sampled every minute from `/metrics` and `/api/pools`, read only) and found blocks per coin. Copy `reports.py` next to `status_page.py`. Run every minute by `systemd/sedra-testnet-status.timer`; `--publish` pushes it to the web host. Tests: `python3 -m unittest discover -s contrib/testnet/tests` |
| `faucet.sh` | sends testnet SDR from the faucet wallet (Go sedrawallet) to one `sedratest:` address |
| `systemd/` | units for a testnet node, the old Go node (criterion 3), the monitor and the status page (with its SSH push connection), the Kaspa testnet-10 and private ZKas nodes, the pool (`sedra-testnet-pool`) and its three wallet daemons (`sedra-testnet-wallet-{kas,sdr,zkas}`, localhost only; secrets come from an `EnvironmentFile`, never from the unit), with `MemoryMax` |
| `web/Caddyfile` | the web host for the status page (testnet.puddlepool.com on the VPS): static files, automatic Let's Encrypt, no client IPs in the log |
| `pool/miningcore-testnet.json` | Miningcore (branch `sedra-merged-mining`): Kaspa testnet-10 parent, ZKas test chain and Sedra testnet as aux chains. Each `genesisHash` must be that chain's testnet genesis; the ZKas pool address must be shielded (`zkastest:p...`); `rewardCrossCheckUrl` is `off` on the parent and on the Sedra aux pool, which is written out for that reason |
| `dryrun/` | a private dry run of the whole kit on one host (loopback, own ports and data dir, activation override) |

The testnet release carries its activation score in `TESTNET_PARAMS` (0.2.0-testnet.1: 345,600; ban start
172,800). `--aux-pow-activation-override=<DAA>` replaces
it for dry runs only (allowed on devnet and testnet, refused on mainnet and simnet).

## Status page

The monitor and `status_page.py` run at home next to the nodes; the page is served from the VPS (seed2), so it stays
reachable when the home network is not, and the public web host never needs access to a node or to the home network.

```
home: monitor -> CSVs -> status_page.py (every minute) --rsync over SSH--> VPS: /var/www/sedra-testnet <- Caddy (HTTPS)
```

- Data: the monitor writes `nodes.csv`, `blocks.csv`, `agreement.csv` and `network.csv` (difficulty and hashrate
  estimate of the reference node; written once the chain is long enough for the 1,000-block estimate), `peers.csv` and
  `recent_blocks.json`, and with `--zkas` the ZKas files above. The page shows what it last received with its time; when the data is more than five
  minutes old, it says so (in the page, and live in the browser when JavaScript is on).
- Push key: a dedicated ed25519 key, owned by the user that runs the monitor (`/var/lib/sedra-testnet-link/vps_link`; on VM 204 `/data/testnet/home/.ssh/vps_link`),
  allowed on the VPS only for one user and one directory:
  `restrict,port-forwarding,permitopen="127.0.0.1:22210",command="rrsync -wo /var/www/sedra-testnet" ssh-ed25519 AAAA... testnetlink`
  in `~testnetlink/.ssh/authorized_keys` (`rrsync` from the rsync package). The key cannot open a shell, read files,
  write outside that directory, or forward to anything but seed2's local gRPC (seed2 runs without `--unsaferpc`). No
  `from=`: the home line has a dynamic address.
- One connection: `systemd/sedra-testnet-link.service` keeps a single SSH master connection open. It carries the
  monitor's tunnel to seed2's gRPC (`--node seed2=grpc://127.0.0.1:22220`) and the push (one `rsync --delay-updates`
  per minute) goes over its socket. Opening a new SSH connection every minute from home could trip
  the home router's intrusion prevention, which blocked port 22 to the VPS after about eight connections in a few
  minutes on 2026-11-24. Without a live master the page is built but not pushed (`STATUS_PUSH_SOCKET`).
- Web host: `web/Caddyfile` (Caddy from Debian, automatic Let's Encrypt; TCP 80 and 443 open; DNS A/AAAA record for the
  name). The CSP in it carries the hash of the page's one inline script; the tests check that they match.
- Operator criteria: `--criteria /etc/sedra-testnet/criteria.json` records criteria 4-7 (and may override 1-3 and 8,
  for example with the ban test's result) with a note and an `https://` evidence link; format in
  `status_assets/criteria.example.json` (an example, not real results).
  Once the public report is out, a `"report"` entry (`summary`, `https://` `link`, optional `corrected`, `note`,
  `badge`) turns step 5 green with that text and the report link, and the top badge into `badge` (default "Report
  published · still running") while merged mining runs. No end date is shown: the testnet keeps running.
  The same file may list agreement rows the operator found to be monitor artifacts:
  `"ignore_agreement": [{"node": "seed2", "hash": "...", "daa_score": 605064, "note": "why"}]`. Only that exact
  (node, block) row is skipped by the page and the 12-hour reports (reports already written stay as they are);
  `agreement.csv` stays as written. Use it only with evidence that both nodes agreed (record it in the pass report).
  A 12-hour report already written is never rewritten; `"report_corrections": [{"report": "2026-12-04-12", "date":
  "2026-12-04", "text": "..."}]` adds a dated correction on top of it (report page, its JSON, the report list and the
  main page's latest-report card).
