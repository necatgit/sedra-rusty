//! SEDRA (#13): the public testnet's measuring tool (SIP-0003 §3). Polls a list of nodes over gRPC and appends CSV
//! files that the pass report is built from (`contrib/testnet/summary.py`):
//!
//! - `nodes.csv`: per node and poll: reachable, network, virtual DAA score, sink, pruning point, synced, peers,
//!   version (criteria 1, 3, 8: who follows which chain, who stopped);
//! - `blocks.csv`: every block accepted by the reference node's selected chain, classified **native** (its own
//!   kHeavyHash meets its target) or **merged** (accepted although it does not, so through a merged-mining proof),
//!   with the coinbase's payout script and extra data (criterion 2; blocks per pool, SIP-0001 §8);
//! - `agreement.csv`: once per poll, the newest reference chain block at least `--depth` DAA deep that the reference
//!   node still has on its selected chain (re-checked, so a block a reorg removed is never used), and whether every
//!   other node has it and has it on its selected chain (criteria 1 and 8; an old node after activation shows
//!   `present=0`);
//! - `network.csv`: once per poll, the reference node's difficulty and network hashrate estimate (status page);
//! - `peers.csv`: per gRPC node and poll, inbound and outbound peers, and how many of them are outside this project
//!   (not a private or loopback address, not `--own-peer`, not what `--own-host` resolves to). Outside peers are written
//!   only as keyed hashes (`peer_salt` in `--out`, made once, never published) and their user agents: never an IP;
//! - `recent_blocks.json`: rewritten each poll, details of the newest Sedra blocks for the status page's block view:
//!   direct parents, coinbase outputs and, for a merged block, the `SDM1` commitment its Kaspa parent's coinbase must
//!   carry (SIP-0001 §4.2, computed from the block's own header). The node's getBlock carries no merged-mining proof,
//!   so the full parent hash is not known here; anyone can check the commitment in the Kaspa block's coinbase.
//!
//! With `--zkas NAME=grpc://HOST:PORT` (decision D11, proposed criterion 9: the testnet pool also merges a private
//! ZKas test chain under the same Kaspa parents) it follows that ZKas node's selected chain the same way:
//!
//! - `zkas.csv`: per poll, the ZKas node's state; `zkas_blocks.csv`: its blocks, same columns as `blocks.csv` (ZKas
//!   uses the same kHeavyHash, so native/merged is decided the same way);
//! - `shared_parents.csv`: a Sedra block and a ZKas block merged-mined from the same Kaspa parent. Both chains require a
//!   merged block's nonce to be the first 8 bytes (LE) of its parent's hash (Sedra SIP-0001 §4.3, ZKas
//!   `AuxPow::nonce_binding`), so equal nonces mean one parent. Matched in memory over the last 200,000 merged blocks of
//!   each chain; pairs whose first block came before a monitor restart are not found.
//!
//! The first `--node` is the reference and must be an upgraded (merged-mining) node reached over gRPC. The Go node
//! sedrad v2.0.0 does not answer this gRPC client (requests time out, found in the dry run 2026-11-20), so an old Go
//! node is given as `sedractl://HOST:PORT` and asked through Go's own `sedractl` (binary from `$SEDRACTL`, default
//! `sedractl` on PATH; network flag from `$SEDRACTL_NET`, default `--testnet`). Lines starting with `ALERT` go to
//! stdout for the operator.
//!
//! Usage: sedra-testnet-monitor --out DIR --node seed1=grpc://127.0.0.1:22210 [--node old-go=sedractl://127.0.0.1:22230]...
//!        [--zkas zkas=grpc://ZKAS_HOST:16820] [--interval 60] [--depth 100] [--from CHAIN_BLOCK_HASH] [--once]

use kaspa_consensus_core::{auxpow::AuxPow, config::genesis::TESTNET_GENESIS, header::Header};
use kaspa_hashes::{Hash, HasherBase};
use kaspa_grpc_client::GrpcClient;
use kaspa_rpc_core::{api::rpc::RpcApi, RpcBlock, RpcHash, RpcPeerInfo};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    fs::{self, OpenOptions},
    io::{Read, Write},
    net::{IpAddr, ToSocketAddrs},
    path::{Path, PathBuf},
    str::FromStr,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

struct Node {
    name: String,
    url: String,
    client: Option<GrpcClient>,
}

/// Go `sedractl` answer as JSON, or the error it reports.
fn sedractl(server: &str, args: &[&str]) -> Result<serde_json::Value, String> {
    let bin = std::env::var("SEDRACTL").unwrap_or_else(|_| "sedractl".into());
    let net = std::env::var("SEDRACTL_NET").unwrap_or_else(|_| "--testnet".into());
    let out = std::process::Command::new(&bin)
        .arg(&net)
        .arg("-s")
        .arg(server)
        .args(args)
        .output()
        .map_err(|e| format!("{bin}: {e}"))?;
    let v: serde_json::Value = serde_json::from_slice(&out.stdout).map_err(|e| format!("sedractl output: {e}"))?;
    let resp = v.as_object().and_then(|o| o.values().next()).cloned().ok_or("empty sedractl answer")?;
    match resp.get("error") {
        Some(e) if !e.is_null() => Err(e.get("message").and_then(|m| m.as_str()).unwrap_or("error").to_string()),
        _ => Ok(resp),
    }
}

fn js(v: &serde_json::Value, k: &str) -> String {
    match v.get(k) {
        Some(serde_json::Value::String(s)) => s.clone(),
        Some(serde_json::Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

impl Node {
    fn ctl(&self) -> Option<&str> {
        self.url.strip_prefix("sedractl://")
    }

    async fn client(&mut self) -> Result<&GrpcClient, String> {
        if self.client.is_none() {
            let c = tokio::time::timeout(Duration::from_secs(10), GrpcClient::connect(self.url.clone()))
                .await
                .map_err(|_| "connect timeout".to_string())?
                .map_err(|e| e.to_string())?;
            self.client = Some(c);
        }
        Ok(self.client.as_ref().unwrap())
    }
}

struct Opts {
    out: PathBuf,
    nodes: Vec<Node>,
    zkas: Option<Node>,
    interval: Duration,
    depth: u64,
    from: Option<RpcHash>,
    once: bool,
    own_peers: Vec<IpAddr>,
    own_hosts: Vec<String>,
    genesis: Hash,
    zkas_genesis: Hash,
    print: Option<RpcHash>,
}

fn usage() -> ! {
    eprintln!(
        "usage: sedra-testnet-monitor --out DIR --node NAME=grpc://HOST:PORT [--node ...] [--zkas NAME=grpc://HOST:PORT] \
         [--interval SECS] [--depth DAA] [--from HASH] [--once] [--own-peer IP]... [--own-host HOST]... [--genesis HASH] [--zkas-genesis HASH] [--print HASH]"
    );
    std::process::exit(2)
}

fn parse() -> Opts {
    let (mut out, mut nodes, mut interval, mut depth, mut from, mut once) = (None, Vec::new(), 60, 100, None, false);
    let mut zkas = None;
    let (mut own_peers, mut own_hosts, mut genesis) = (Vec::new(), Vec::new(), TESTNET_GENESIS.hash);
    let (mut zkas_genesis, mut print) = (Hash::from_str(ZKAS_TESTNET_GENESIS).unwrap(), None);
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        let mut val = || args.next().unwrap_or_else(|| usage());
        match a.as_str() {
            "--out" => out = Some(PathBuf::from(val())),
            "--node" => {
                let v = val();
                let (name, url) = v.split_once('=').unwrap_or_else(|| usage());
                nodes.push(Node { name: name.to_string(), url: url.to_string(), client: None });
            }
            "--zkas" => {
                let v = val();
                let (name, url) = v.split_once('=').unwrap_or_else(|| usage());
                zkas = Some(Node { name: name.to_string(), url: url.to_string(), client: None });
            }
            "--interval" => interval = val().parse().unwrap_or_else(|_| usage()),
            "--depth" => depth = val().parse().unwrap_or_else(|_| usage()),
            "--from" => from = Some(RpcHash::from_str(&val()).unwrap_or_else(|_| usage())),
            "--once" => once = true,
            "--own-peer" => own_peers.push(val().parse().unwrap_or_else(|_| usage())),
            "--own-host" => own_hosts.push(val()),
            "--genesis" => genesis = Hash::from_str(&val()).unwrap_or_else(|_| usage()),
            "--zkas-genesis" => zkas_genesis = Hash::from_str(&val()).unwrap_or_else(|_| usage()),
            "--print" => print = Some(RpcHash::from_str(&val()).unwrap_or_else(|_| usage())),
            _ => usage(),
        }
    }
    if nodes.is_empty() {
        usage()
    }
    Opts {
        out: out.unwrap_or_else(|| usage()),
        nodes,
        zkas,
        interval: Duration::from_secs(interval),
        depth,
        from,
        once,
        own_peers,
        own_hosts,
        genesis,
        zkas_genesis,
        print,
    }
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs()
}

/// CSV-safe text: no commas, quotes or line breaks, printable ASCII only.
fn clean(s: &str) -> String {
    s.chars().map(|c| if c.is_ascii_graphic() && c != ',' && c != '"' { c } else if c == ' ' { ' ' } else { '?' }).collect()
}

fn append(dir: &Path, file: &str, header: &str, line: &str) {
    let path = dir.join(file);
    let new = !path.exists();
    let mut f = OpenOptions::new().create(true).append(true).open(&path).expect("open csv");
    if new {
        writeln!(f, "{header}").unwrap();
    }
    writeln!(f, "{line}").unwrap();
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

/// The coinbase payload of a Kaspa-family block: blue score (8), subsidy (8), script version (2), script length (1),
/// script, then the miner's extra data.
fn coinbase_parts(payload: &[u8]) -> (String, String) {
    if payload.len() < 19 {
        return (String::new(), String::new());
    }
    let len = payload[18] as usize;
    let script = payload.get(19..19 + len).unwrap_or(&[]);
    let extra = payload.get(19 + len..).unwrap_or(&[]);
    (hex(script), clean(&String::from_utf8_lossy(extra)))
}

/// Native when the header's own kHeavyHash meets its own target; an accepted block that does not was accepted through
/// its merged-mining proof (SIP-0001 §4.4).
fn kind(block: &RpcBlock) -> &'static str {
    let header = Header::from(&block.header);
    if kaspa_pow::State::new(&header).check_pow(header.nonce).0 {
        "native"
    } else {
        "merged"
    }
}

struct State {
    cursor: Option<RpcHash>,
    seen: HashSet<RpcHash>,
    seen_order: VecDeque<RpcHash>,
}

impl State {
    fn remember(&mut self, h: RpcHash) -> bool {
        if !self.seen.insert(h) {
            return false;
        }
        self.seen_order.push_back(h);
        if self.seen_order.len() > 200_000 {
            let old = self.seen_order.pop_front().unwrap();
            self.seen.remove(&old);
        }
        true
    }
}

const NODES_HEADER: &str =
    "unix_time,node,status,network,virtual_daa_score,sink,pruning_point,block_count,is_synced,peers,server_version,error";

async fn poll_nodes(o: &mut Opts) -> Vec<Option<(u64, RpcHash)>> {
    let mut result = Vec::new();
    let (own_peers, own_hosts, out) = (o.own_peers.clone(), o.own_hosts.clone(), o.out.clone());
    for node in o.nodes.iter_mut() {
        let t = now();
        if let Some(server) = node.ctl().map(str::to_string) {
            let r = (|| -> Result<(String, u64, String), String> {
                let dag = sedractl(&server, &["GetBlockDagInfo"])?;
                let info = sedractl(&server, &["GetInfo"])?;
                let peers = sedractl(&server, &["GetConnectedPeerInfo"])
                    .map(|p| p.get("infos").and_then(|i| i.as_array()).map_or(0, |a| a.len()).to_string())
                    .unwrap_or_default();
                let daa: u64 = js(&dag, "virtualDaaScore").parse().unwrap_or(0);
                let sink = dag.get("virtualParentHashes").and_then(|v| v.get(0)).and_then(|v| v.as_str()).unwrap_or("").to_string();
                let synced = info.get("isSynced").and_then(|v| v.as_bool()).unwrap_or(false);
                let line = format!(
                    "{t},{},ok,{},{daa},{sink},{},{},{},{peers},{},",
                    node.name,
                    js(&dag, "networkName"),
                    js(&dag, "pruningPointHash"),
                    js(&dag, "blockCount"),
                    synced as u8,
                    clean(&js(&info, "serverVersion"))
                );
                Ok((line, daa, sink))
            })();
            let line = match r {
                Ok((line, daa, sink)) => {
                    result.push(Some((daa, RpcHash::from_str(&sink).unwrap_or_default())));
                    line
                }
                Err(e) => {
                    result.push(None);
                    println!("ALERT {t} node {} unreachable: {}", node.name, clean(&e));
                    format!("{t},{},error,,,,,,,,,{}", node.name, clean(&e))
                }
            };
            append(&o.out, "nodes.csv", NODES_HEADER, &line);
            continue;
        }
        let r: Result<(String, u64), String> = async {
            let c = node.client().await?;
            let dag = c.get_block_dag_info().await.map_err(|e| e.to_string())?;
            let info = c.get_info().await.map_err(|e| e.to_string())?;
            let peer_info = c.get_connected_peer_info().await.ok().map(|p| p.peer_info);
            let peers = peer_info.as_ref().map(|p| p.len().to_string()).unwrap_or_default();
            if let Some(p) = &peer_info {
                let own = own_addresses(&own_peers, &own_hosts);
                append(&out, "peers.csv", PEERS_HEADER, &peers_line(t, &node.name, p, &own, &salt(&out)));
            }
            let line = format!(
                "{t},{},ok,{},{},{},{},{},{},{},{},",
                node.name,
                dag.network,
                dag.virtual_daa_score,
                dag.sink,
                dag.pruning_point_hash,
                dag.block_count,
                info.is_synced as u8,
                peers,
                clean(&info.server_version)
            );
            if !info.is_synced {
                println!("ALERT {t} node {} reports not synced (DAA {})", node.name, dag.virtual_daa_score);
            }
            result.push(Some((dag.virtual_daa_score, dag.sink)));
            Ok((line, dag.virtual_daa_score))
        }
        .await;
        let line = match r {
            Ok((line, _)) => line,
            Err(e) => {
                node.client = None;
                result.push(None);
                println!("ALERT {t} node {} unreachable: {}", node.name, clean(&e));
                format!("{t},{},error,,,,,,,,,{}", node.name, clean(&e))
            }
        };
        append(&o.out, "nodes.csv", NODES_HEADER, &line);
    }
    result
}

/// The reference node's difficulty and its network hashrate estimate (DAA window of 1,000 blocks) into `network.csv`,
/// for the status page. A failed call only leaves the poll out; nodes.csv already records reachability.
async fn poll_network(o: &mut Opts, ref_daa: u64) {
    let out = o.out.clone();
    let t = now();
    let Ok(c) = o.nodes[0].client().await else { return };
    let (Ok(dag), Ok(hps)) = (c.get_block_dag_info().await, c.estimate_network_hashes_per_second(1000, None).await) else {
        return;
    };
    let line = format!("{t},{ref_daa},{},{hps}", dag.difficulty);
    append(&out, "network.csv", "unix_time,virtual_daa_score,difficulty,hashes_per_second", &line);
}

const PEERS_HEADER: &str = "unix_time,node,inbound,outbound,outside_inbound,outside_outbound,outside_keys,outside_agents";

/// Addresses of this project's own hosts: `--own-peer` plus what each `--own-host` resolves to now (a home address
/// can change). Private and loopback addresses are always own.
fn own_addresses(peers: &[IpAddr], hosts: &[String]) -> Vec<IpAddr> {
    let mut own = peers.to_vec();
    for h in hosts {
        if let Ok(a) = (h.as_str(), 0).to_socket_addrs() {
            own.extend(a.map(|s| canonical(s.ip())));
        }
    }
    own
}

/// An IPv4 address mapped into IPv6 is compared as IPv4.
fn canonical(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(ip),
        v4 => v4,
    }
}

fn is_outside(ip: IpAddr, own: &[IpAddr]) -> bool {
    let ip = canonical(ip);
    let private = match ip {
        IpAddr::V4(v) => v.is_private() || v.is_loopback() || v.is_link_local() || v.is_unspecified(),
        IpAddr::V6(v) => v.is_loopback() || v.is_unspecified() || (v.segments()[0] & 0xfe00) == 0xfc00 || (v.segments()[0] & 0xffc0) == 0xfe80,
    };
    !private && !own.contains(&ip)
}

/// The secret that keys the outside peers' hashes, made once from /dev/urandom and kept in `--out` (mode 0600).
fn salt(dir: &Path) -> Vec<u8> {
    let path = dir.join("peer_salt");
    if let Ok(s) = fs::read(&path) {
        if s.len() >= 16 {
            return s;
        }
    }
    let mut s = vec![0u8; 32];
    if let Ok(mut f) = fs::File::open("/dev/urandom") {
        f.read_exact(&mut s).ok();
    }
    if let Ok(mut f) = OpenOptions::new().create(true).write(true).truncate(true).open(&path) {
        f.write_all(&s).ok();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).ok();
        }
    }
    s
}

/// A peer's key: a keyed hash of its IP (never the IP), stable while `peer_salt` stays.
fn peer_key(ip: IpAddr, salt: &[u8]) -> String {
    let mut h = kaspa_hashes::BlockHash::new();
    h.update(salt).update(canonical(ip).to_string().as_bytes());
    h.finalize().to_string()[..12].to_string()
}

fn peers_line(t: u64, node: &str, peers: &[RpcPeerInfo], own: &[IpAddr], salt: &[u8]) -> String {
    let (mut inb, mut outb, mut oin, mut oout, mut keys, mut agents) = (0, 0, 0, 0, Vec::new(), Vec::new());
    for p in peers {
        let ip: IpAddr = *p.address.ip;
        if p.is_outbound {
            outb += 1
        } else {
            inb += 1
        }
        if is_outside(ip, own) {
            if p.is_outbound {
                oout += 1
            } else {
                oin += 1
            }
            keys.push(peer_key(ip, salt));
            agents.push(clean(&p.user_agent).replace(';', "?"));
        }
    }
    format!("{t},{node},{inb},{outb},{oin},{oout},{},{}", keys.join(";"), agents.join(";"))
}

/// The commitment a merged block's Kaspa parent carries in its coinbase payload, as the payload has it (ASCII):
/// Sedra `SDM1` + base64url of H("sedra_aux_bind1" || genesis || nonce-free header hash) (SIP-0001 §4.2); ZKas `ZKM1` +
/// lowercase hex of H("zkas_aux_bind1" || genesis || nonce-free header hash) (zkas-rusty `AuxPow::bound_commitment`).
fn commitment(chain: usize, genesis: Hash, header: &Header) -> String {
    let nonce_free = AuxPow::nonce_free_header_hash(header);
    if chain == SEDRA {
        String::from_utf8_lossy(&AuxPow::tagged_commitment(AuxPow::commitment(genesis, nonce_free))).to_string()
    } else {
        let mut h = kaspa_hashes::BlockHash::new();
        h.update(b"zkas_aux_bind1").update(genesis).update(nonce_free);
        format!("ZKM1{}", h.finalize())
    }
}

/// Details of the newest blocks of one chain for the status page's block view (`recent_blocks.json` for Sedra,
/// `zkas_recent_blocks.json` for ZKas), newest last. Read back at start, so a restart keeps them.
struct Details {
    chain: usize,
    genesis: Hash,
    file: &'static str,
    blocks: VecDeque<serde_json::Value>,
}

impl Details {
    /// About 3 h of Sedra blocks at the testnet's rate (native and merged), more than the page's 3 h window.
    const KEEP: usize = 12_000;

    fn new(chain: usize, genesis: Hash, dir: &Path) -> Self {
        let file = if chain == SEDRA { "recent_blocks.json" } else { "zkas_recent_blocks.json" };
        let blocks = fs::read(dir.join(file))
            .ok()
            .and_then(|b| serde_json::from_slice::<Vec<serde_json::Value>>(&b).ok())
            .map(VecDeque::from)
            .unwrap_or_default();
        Self { chain, genesis, file, blocks }
    }

    fn details(&self, b: &RpcBlock, kind: &str) -> serde_json::Value {
        let header = Header::from(&b.header);
        let outputs: Vec<serde_json::Value> = b
            .transactions
            .first()
            .map(|tx| {
                tx.outputs
                    .iter()
                    .map(|o| serde_json::json!({"script": hex(o.script_public_key.script()), "value": o.value}))
                    .collect()
            })
            .unwrap_or_default();
        serde_json::json!({
            "hash": b.header.hash.to_string(),
            "daa": b.header.daa_score,
            "parents": b.header.direct_parents().iter().map(|h| h.to_string()).collect::<Vec<_>>(),
            "bits": b.header.bits,
            "coinbase_outputs": outputs,
            "commitment": (kind == "merged").then(|| commitment(self.chain, self.genesis, &header)),
        })
    }

    fn add(&mut self, b: &RpcBlock, kind: &str) {
        let d = self.details(b, kind);
        self.blocks.push_back(d);
        while self.blocks.len() > Self::KEEP {
            self.blocks.pop_front();
        }
    }

    fn write(&self, dir: &Path) {
        let tmp = dir.join(format!(".{}.tmp", self.file));
        if fs::write(&tmp, serde_json::Value::Array(self.blocks.iter().cloned().collect()).to_string()).is_ok() {
            fs::rename(&tmp, dir.join(self.file)).ok();
        }
    }
}

/// zkas-rusty's testnet genesis (`zkasd --testnet --netsuffix=10`, the pool's private ZKas test chain); --zkas-genesis
/// for another.
const ZKAS_TESTNET_GENESIS: &str = "d5d97eecaa0bad6a4a05627bcb4d99aa22f1632458e18a7b2b30e2fd5b4c2f9b";
const SEDRA: usize = 0;
const ZKAS: usize = 1;
const BLOCKS_HEADER: &str =
    "unix_time,hash,daa_score,blue_score,timestamp_ms,kind,is_chain_block,red,accepted_by,payout_script,extra_data,nonce";

/// Recent merged blocks of both chains by nonce, to find the Sedra and ZKas blocks from one Kaspa parent (see the
/// module comment: on both chains a merged block's nonce is the first 8 bytes of its parent's hash).
#[derive(Default)]
struct Parents {
    by_nonce: [HashMap<u64, RpcHash>; 2],
    order: [VecDeque<u64>; 2],
}

impl Parents {
    const KEEP: usize = 200_000;

    /// Records a merged block of `chain` (SEDRA or ZKAS) and returns the other chain's block from the same parent.
    fn add(&mut self, chain: usize, nonce: u64, hash: RpcHash) -> Option<RpcHash> {
        if self.by_nonce[chain].insert(nonce, hash).is_none() {
            self.order[chain].push_back(nonce);
            if self.order[chain].len() > Self::KEEP {
                let old = self.order[chain].pop_front().unwrap();
                self.by_nonce[chain].remove(&old);
            }
        }
        self.by_nonce[1 - chain].get(&nonce).copied()
    }
}

/// The first 8 bytes of the Kaspa parent's hash, as hex, from a merged block's nonce.
fn parent_prefix(nonce: u64) -> String {
    hex(&nonce.to_le_bytes())
}

/// Follows a node's selected chain from the cursor and classifies every block each new chain block accepts (its merge
/// set) into `file`. Merged blocks go to `parents`; a match with the other chain is written to shared_parents.csv.
/// Returns the chain blocks added, oldest first.
#[allow(clippy::too_many_arguments)]
async fn follow_chain(
    node: &mut Node,
    out: &Path,
    file: &str,
    chain_id: usize,
    st: &mut State,
    parents: &mut Parents,
    sink: RpcHash,
    mut details: Option<&mut Details>,
) -> Result<Vec<RpcBlock>, String> {
    let name = node.name.clone();
    let c = node.client().await?;
    let start = match st.cursor {
        Some(h) => h,
        None => {
            st.cursor = Some(sink);
            return Ok(vec![]);
        }
    };
    let vc = c.get_virtual_chain_from_block(start, false).await.map_err(|e| e.to_string())?;
    let t = now();
    for removed in &vc.removed_chain_block_hashes {
        println!("ALERT {t} {name} chain reorg: {removed} left the selected chain");
    }
    let mut chain = Vec::new();
    for h in &vc.added_chain_block_hashes {
        let cb = c.get_block(*h, false).await.map_err(|e| e.to_string())?;
        let vd = cb.verbose_data.as_ref().ok_or("no verbose data")?;
        let reds: HashSet<RpcHash> = vd.merge_set_reds_hashes.iter().copied().collect();
        for m in vd.merge_set_blues_hashes.iter().chain(vd.merge_set_reds_hashes.iter()).chain(std::iter::once(h)) {
            if !st.remember(*m) {
                continue;
            }
            let b = c.get_block(*m, true).await.map_err(|e| e.to_string())?;
            let (script, extra) = b.transactions.first().map(|tx| coinbase_parts(&tx.payload)).unwrap_or_default();
            let is_chain = b.verbose_data.as_ref().map_or(false, |v| v.is_chain_block);
            let k = kind(&b);
            if let Some(d) = details.as_mut() {
                d.add(&b, k);
            }
            let nonce = b.header.nonce;
            append(
                out,
                file,
                BLOCKS_HEADER,
                &format!(
                    "{t},{m},{},{},{},{k},{},{},{h},{script},{extra},{}",
                    b.header.daa_score,
                    b.header.blue_score,
                    b.header.timestamp,
                    is_chain as u8,
                    reds.contains(m) as u8,
                    parent_prefix(nonce)
                ),
            );
            if k == "merged" {
                if let Some(other) = parents.add(chain_id, nonce, *m) {
                    let (sedra, zkas) = if chain_id == SEDRA { (*m, other) } else { (other, *m) };
                    append(
                        out,
                        "shared_parents.csv",
                        "unix_time,parent_prefix,sedra_hash,zkas_hash",
                        &format!("{t},{},{sedra},{zkas}", parent_prefix(nonce)),
                    );
                }
            }
        }
        st.cursor = Some(*h);
        chain.push(cb);
    }
    Ok(chain)
}

/// The ZKas node's state into `zkas.csv`; returns its sink when it answered. Avoids GetBlockDagInfo and GetServerInfo:
/// this client parses their network name and accepts only Sedra's (`zkas-testnet-10` fails, found on VM 204
/// 2026-11-25), so the DAA score is the sink block's and the network column holds the fixed name `zkas`.
async fn poll_zkas(node: &mut Node, out: &Path) -> Option<RpcHash> {
    let t = now();
    let r: Result<(String, RpcHash), String> = async {
        let c = node.client().await?;
        let sink = c.get_sink().await.map_err(|e| e.to_string())?.sink;
        let daa = c.get_block(sink, false).await.map_err(|e| e.to_string())?.header.daa_score;
        let count = c.get_block_count().await.map_err(|e| e.to_string())?.block_count;
        let info = c.get_info().await.map_err(|e| e.to_string())?;
        let line = format!("{t},{},ok,zkas,{daa},{sink},{count},{},{},", node.name, info.is_synced as u8, clean(&info.server_version));
        Ok((line, sink))
    }
    .await;
    let header = "unix_time,node,status,network,virtual_daa_score,sink,block_count,is_synced,server_version,error";
    match r {
        Ok((line, sink)) => {
            append(out, "zkas.csv", header, &line);
            Some(sink)
        }
        Err(e) => {
            node.client = None;
            println!("ALERT {t} ZKas node {} unreachable: {}", node.name, clean(&e));
            append(out, "zkas.csv", header, &format!("{t},{},error,,,,,,,{}", node.name, clean(&e)));
            None
        }
    }
}

/// The newest recorded chain block at least `depth` DAA deep that the reference node still has on its selected chain.
/// A block a reorg took off the reference chain is dropped from `recent` (found 2026-12-04: a one-block reorg at the
/// tip left a block in `recent`, and the agreement check then reported seed2 as off the chain for a block neither
/// seed had on it). `on_ref_chain` answers None when the reference cannot be asked: then nothing is picked.
async fn reference_chain_block<F, Fut>(
    recent: &mut VecDeque<(u64, RpcHash)>,
    depth: u64,
    ref_daa: u64,
    mut on_ref_chain: F,
) -> Option<(u64, RpcHash)>
where
    F: FnMut(RpcHash) -> Fut,
    Fut: std::future::Future<Output = Option<bool>>,
{
    loop {
        let i = recent.iter().rposition(|(d, _)| *d + depth <= ref_daa)?;
        let (daa, hash) = recent[i];
        match on_ref_chain(hash).await? {
            true => return Some((daa, hash)),
            false => {
                println!("ALERT {} reference chain block {hash} (DAA {daa}) left the reference chain; not used", now());
                recent.remove(i);
            }
        }
    }
}

/// Asks every other node about the newest recorded chain block that is at least `depth` DAA deep and still on the
/// reference node's selected chain.
async fn check_agreement(o: &mut Opts, recent: &mut VecDeque<(u64, RpcHash)>, ref_daa: u64) {
    let Ok(rc) = o.nodes[0].client().await.map(|c| c.clone()) else { return };
    let picked = reference_chain_block(recent, o.depth, ref_daa, |hash| {
        let rc = rc.clone();
        async move { rc.get_block(hash, false).await.ok().map(|b| b.verbose_data.as_ref().map_or(false, |v| v.is_chain_block)) }
    })
    .await;
    let Some((daa, hash)) = picked else { return };
    let out = o.out.clone();
    let t = now();
    for node in o.nodes.iter_mut().skip(1) {
        if let Some(server) = node.ctl().map(str::to_string) {
            let line = match sedractl(&server, &["GetBlock", &hash.to_string(), "false"]) {
                Ok(b) => {
                    let on_chain =
                        b.pointer("/block/verboseData/isChainBlock").and_then(|v| v.as_bool()).unwrap_or(false);
                    if !on_chain {
                        println!("ALERT {t} node {} has {hash} (DAA {daa}) but not on its selected chain", node.name);
                    }
                    format!("{t},{hash},{daa},{},1,{}", node.name, on_chain as u8)
                }
                Err(e) if e.contains("not found") => {
                    println!("ALERT {t} node {} does not have reference chain block {hash} (DAA {daa})", node.name);
                    format!("{t},{hash},{daa},{},0,0", node.name)
                }
                Err(_) => continue,
            };
            append(&out, "agreement.csv", "unix_time,hash,daa_score,node,present,is_chain_block", &line);
            continue;
        }
        let line = match node.client().await {
            Ok(c) => match c.get_block(hash, false).await {
                Ok(b) => {
                    let on_chain = b.verbose_data.as_ref().map_or(false, |v| v.is_chain_block);
                    if !on_chain {
                        println!("ALERT {t} node {} has {hash} (DAA {daa}) but not on its selected chain", node.name);
                    }
                    format!("{t},{hash},{daa},{},1,{}", node.name, on_chain as u8)
                }
                Err(_) => {
                    println!("ALERT {t} node {} does not have reference chain block {hash} (DAA {daa})", node.name);
                    format!("{t},{hash},{daa},{},0,0", node.name)
                }
            },
            Err(_) => continue, // unreachable is already in nodes.csv
        };
        append(&out, "agreement.csv", "unix_time,hash,daa_score,node,present,is_chain_block", &line);
    }
}

#[tokio::main]
async fn main() {
    let mut o = parse();
    fs::create_dir_all(&o.out).expect("create --out");
    let cursor_file = o.out.join("cursor");
    let cursor = o.from.or_else(|| fs::read_to_string(&cursor_file).ok().and_then(|s| RpcHash::from_str(s.trim()).ok()));
    let mut st = State { cursor, seen: HashSet::new(), seen_order: VecDeque::new() };
    let zkas_cursor_file = o.out.join("zkas_cursor");
    let zkas_cursor = fs::read_to_string(&zkas_cursor_file).ok().and_then(|s| RpcHash::from_str(s.trim()).ok());
    let mut zst = State { cursor: zkas_cursor, seen: HashSet::new(), seen_order: VecDeque::new() };
    let mut parents = Parents::default();
    let mut recent: VecDeque<(u64, RpcHash)> = VecDeque::new();
    if let Some(h) = o.print {
        // one block's details, from the ZKas node with --zkas, else from the reference node; for checking by hand
        let (node, chain, genesis) = match o.zkas.as_mut() {
            Some(z) => (z, ZKAS, o.zkas_genesis),
            None => (&mut o.nodes[0], SEDRA, o.genesis),
        };
        let b = node.client().await.expect("connect").get_block(h, true).await.expect("getBlock");
        let k = kind(&b);
        println!("{}", Details { chain, genesis, file: "", blocks: VecDeque::new() }.details(&b, k));
        return;
    }
    let mut details = Details::new(SEDRA, o.genesis, &o.out);
    let mut zdetails = Details::new(ZKAS, o.zkas_genesis, &o.out);
    println!("monitoring {} nodes, reference {} ({}), output {}", o.nodes.len(), o.nodes[0].name, o.nodes[0].url, o.out.display());
    if let Some(z) = &o.zkas {
        println!("following ZKas node {} ({}) for shared Kaspa parents", z.name, z.url);
    }
    loop {
        let polled = poll_nodes(&mut o).await;
        let out = o.out.clone();
        if let Some(Some((ref_daa, sink))) = polled.first().copied() {
            poll_network(&mut o, ref_daa).await;
            let r = follow_chain(&mut o.nodes[0], &out, "blocks.csv", SEDRA, &mut st, &mut parents, sink, Some(&mut details)).await;
            details.write(&out);
            match r {
                Ok(chain) => {
                    for b in chain {
                        recent.push_back((b.header.daa_score, b.header.hash));
                    }
                    while recent.len() > 10_000 {
                        recent.pop_front();
                    }
                    if let Some(c) = st.cursor {
                        fs::write(&cursor_file, c.to_string()).ok();
                    }
                }
                Err(e) => {
                    o.nodes[0].client = None;
                    println!("ALERT {} following the reference chain failed: {}", now(), clean(&e));
                }
            }
            check_agreement(&mut o, &mut recent, ref_daa).await;
        }
        if let Some(z) = o.zkas.as_mut() {
            if let Some(zsink) = poll_zkas(z, &out).await {
                let r = follow_chain(z, &out, "zkas_blocks.csv", ZKAS, &mut zst, &mut parents, zsink, Some(&mut zdetails)).await;
                zdetails.write(&out);
                match r {
                    Ok(_) => {
                        if let Some(c) = zst.cursor {
                            fs::write(&zkas_cursor_file, c.to_string()).ok();
                        }
                    }
                    Err(e) => {
                        z.client = None;
                        println!("ALERT {} following the ZKas chain failed: {}", now(), clean(&e));
                    }
                }
            }
        }
        if o.once {
            break;
        }
        tokio::time::sleep(o.interval).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn h(b: u8) -> RpcHash {
        RpcHash::from_bytes([b; 32])
    }

    #[test]
    fn outside_peers_are_counted_without_their_address() {
        use kaspa_utils::networking::{IpAddress, NetAddress};
        let peer = |ip: &str, outbound: bool| RpcPeerInfo {
            id: Default::default(),
            address: NetAddress::new(IpAddress::from_str(ip).unwrap(), 22211),
            last_ping_duration: 0,
            is_outbound: outbound,
            time_offset: 0,
            user_agent: "/kaspad:1.0.1/kaspad:1.0.1/".into(),
            advertised_protocol_version: 7,
            time_connected: 0,
            is_ibd_peer: false,
        };
        let own: Vec<IpAddr> = vec!["198.51.100.7".parse().unwrap()];
        let peers = [
            peer("127.0.0.1", false),
            peer("10.0.0.5", false),
            peer("198.51.100.7", true), // own (e.g. the other seed)
            peer("::ffff:198.51.100.7", false), // own, as IPv4 mapped into IPv6
            peer("203.0.113.9", false),       // outside
        ];
        let line = peers_line(5, "seed1", &peers, &own, b"salt-salt-salt-salt");
        let f: Vec<&str> = line.split(',').collect();
        assert_eq!(&f[..6], &["5", "seed1", "4", "1", "1", "0"]);
        assert_eq!(f[6].len(), 12);
        assert_eq!(f[7], "/kaspad:1.0.1/kaspad:1.0.1/");
        assert!(!line.contains("203.0.113"));
        assert_ne!(peer_key("203.0.113.9".parse().unwrap(), b"a-different-salt"), f[6]);
    }

    #[test]
    fn commitments_have_the_payload_form() {
        let header = Header::from_precomputed_hash(Hash::from_bytes([7; 32]), vec![Hash::from_bytes([9; 32])]);
        let sdm1 = commitment(SEDRA, TESTNET_GENESIS.hash, &header);
        assert!(sdm1.starts_with("SDM1") && sdm1.len() == 47);
        assert!(sdm1[4..].bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_'));
        let zkm1 = commitment(ZKAS, Hash::from_str(ZKAS_TESTNET_GENESIS).unwrap(), &header);
        assert!(zkm1.starts_with("ZKM1") && zkm1.len() == 68);
        assert!(zkm1[4..].bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)));
        // another genesis gives another commitment: a testnet commitment does not fit another network
        assert_ne!(zkm1, commitment(ZKAS, TESTNET_GENESIS.hash, &header));
    }

    #[test]
    fn shared_parent_found_from_either_side() {
        let mut p = Parents::default();
        assert_eq!(p.add(SEDRA, 7, h(1)), None);
        assert_eq!(p.add(ZKAS, 8, h(2)), None);
        assert_eq!(p.add(ZKAS, 7, h(3)), Some(h(1)));
        assert_eq!(p.add(SEDRA, 8, h(4)), Some(h(2)));
    }

    #[test]
    fn old_nonces_are_forgotten() {
        let mut p = Parents::default();
        p.add(SEDRA, 0, h(1));
        for n in 1..=Parents::KEEP as u64 {
            p.add(SEDRA, n, h(2));
        }
        assert_eq!(p.add(ZKAS, 0, h(3)), None);
        assert_eq!(p.add(ZKAS, 1, h(3)), Some(h(2)));
    }

    // 2026-12-04 08:59 UTC: block 3ed11a03 (DAA 605,064) had left the reference chain in a one-block reorg but
    // stayed in `recent`; the agreement check asked seed2 about it and recorded a false "not on its chain".
    #[tokio::test]
    async fn reorged_block_is_not_used_for_agreement() {
        let mut recent: VecDeque<(u64, RpcHash)> = [(100, h(1)), (150, h(2)), (160, h(3)), (300, h(4))].into();
        let off_chain = h(3);
        let picked = reference_chain_block(&mut recent, 100, 270, |x| async move { Some(x != off_chain) }).await;
        assert_eq!(picked, Some((150, h(2))));
        assert!(!recent.iter().any(|(_, x)| *x == off_chain), "the reorged block is dropped");
        assert_eq!(recent.len(), 3);
    }

    #[tokio::test]
    async fn nothing_picked_when_the_reference_cannot_answer() {
        let mut recent: VecDeque<(u64, RpcHash)> = [(100, h(1)), (150, h(2))].into();
        assert_eq!(reference_chain_block(&mut recent, 100, 300, |_| async { None }).await, None);
        assert_eq!(recent.len(), 2, "nothing dropped on an unanswered check");
        assert_eq!(reference_chain_block(&mut recent, 100, 120, |_| async { Some(true) }).await, None, "none deep enough");
    }

    #[test]
    fn prefix_is_the_parent_hash_start() {
        // nonce = u64::from_le_bytes(parent_hash[0..8])
        let parent = [0xab, 0xcd, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06];
        assert_eq!(parent_prefix(u64::from_le_bytes(parent)), "abcd010203040506");
    }
}
