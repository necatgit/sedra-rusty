mod apply;
mod build;
mod validate;

use std::{
    collections::{
        hash_map::Entry::{self},
        VecDeque,
    },
    sync::{atomic::AtomicBool, Arc},
};

use itertools::Itertools;
use parking_lot::{Mutex, RwLock};
use rocksdb::WriteBatch;

use kaspa_consensus_core::{
    blockhash::{self, BlockHashExtensions},
    config::params::ForkedParam,
    errors::{
        block::RuleError,
        consensus::{ConsensusError, ConsensusResult},
        pruning::{PruningImportError, PruningImportResult},
    },
    header::Header,
    pruning::{PruningPointProof, PruningPointTrustedData},
    trusted::{TrustedGhostdagData, TrustedHeader},
    BlockHashMap, BlockHashSet, BlockLevel, HashMapCustomHasher, KType,
};
use kaspa_core::info;
use kaspa_database::{prelude::StoreResultExtensions, utils::DbLifetime};
use kaspa_consensus_core::config::params::ForkActivation;
use kaspa_hashes::Hash;
use kaspa_pow::auxpow::{calc_block_level_check_pow_gated, AuxRule};
use thiserror::Error;

use crate::{
    consensus::{
        services::{DbDagTraversalManager, DbGhostdagManager, DbParentsManager, DbWindowManager},
        storage::ConsensusStorage,
    },
    model::{
        services::{reachability::MTReachabilityService, relations::MTRelationsService},
        stores::{
            depth::DbDepthStore,
            ghostdag::{DbGhostdagStore, GhostdagStoreReader},
            headers::{DbHeadersStore, HeaderStore, HeaderStoreReader},
            headers_selected_tip::DbHeadersSelectedTipStore,
            past_pruning_points::{DbPastPruningPointsStore, PastPruningPointsStore},
            pruning::{DbPruningStore, PruningStoreReader},
            pruning_samples::{DbPruningSamplesStore, PruningSamplesStore},
            reachability::{DbReachabilityStore, ReachabilityStoreReader},
            relations::{DbRelationsStore, RelationsStoreReader},
            selected_chain::DbSelectedChainStore,
            tips::DbTipsStore,
            virtual_state::{VirtualStateStoreReader, VirtualStores},
            DB,
        },
    },
    processes::window::WindowType,
};

use super::{ghostdag::protocol::GhostdagManager, window::WindowManager};

#[derive(Error, Debug)]
enum PruningProofManagerInternalError {
    #[error("block at depth error: {0}")]
    BlockAtDepth(String),

    #[error("find common ancestor error: {0}")]
    FindCommonAncestor(String),

    #[error("cannot find a common ancestor: {0}")]
    NoCommonAncestor(String),

    #[error("missing headers to build proof: {0}")]
    NotEnoughHeadersToBuildProof(String),
}
type PruningProofManagerInternalResult<T> = std::result::Result<T, PruningProofManagerInternalError>;

struct CachedPruningPointData<T: ?Sized> {
    pruning_point: Hash,
    data: Arc<T>,
}

impl<T> Clone for CachedPruningPointData<T> {
    fn clone(&self) -> Self {
        Self { pruning_point: self.pruning_point, data: self.data.clone() }
    }
}

struct TempProofContext {
    headers_store: Arc<DbHeadersStore>,
    ghostdag_stores: Vec<Arc<DbGhostdagStore>>,
    relations_stores: Vec<DbRelationsStore>,
    reachability_stores: Vec<Arc<RwLock<DbReachabilityStore>>>,
    ghostdag_managers:
        Vec<GhostdagManager<DbGhostdagStore, DbRelationsStore, MTReachabilityService<DbReachabilityStore>, DbHeadersStore>>,
    db_lifetime: DbLifetime,
}

pub struct PruningProofManager {
    db: Arc<DB>,

    headers_store: Arc<DbHeadersStore>,
    reachability_store: Arc<RwLock<DbReachabilityStore>>,
    reachability_relations_store: Arc<RwLock<DbRelationsStore>>,
    reachability_service: MTReachabilityService<DbReachabilityStore>,
    ghostdag_store: Arc<DbGhostdagStore>,
    relations_stores: Arc<RwLock<Vec<DbRelationsStore>>>,
    level_relations_services: Vec<MTRelationsService<DbRelationsStore>>,
    pruning_point_store: Arc<RwLock<DbPruningStore>>,
    past_pruning_points_store: Arc<DbPastPruningPointsStore>,
    virtual_stores: Arc<RwLock<VirtualStores>>,
    body_tips_store: Arc<RwLock<DbTipsStore>>,
    headers_selected_tip_store: Arc<RwLock<DbHeadersSelectedTipStore>>,
    depth_store: Arc<DbDepthStore>,
    selected_chain_store: Arc<RwLock<DbSelectedChainStore>>,
    pruning_samples_store: Arc<DbPruningSamplesStore>,

    ghostdag_manager: DbGhostdagManager,
    traversal_manager: DbDagTraversalManager,
    window_manager: DbWindowManager,
    parents_manager: DbParentsManager,

    cached_proof: Mutex<Option<CachedPruningPointData<PruningPointProof>>>,
    cached_anticone: Mutex<Option<CachedPruningPointData<PruningPointTrustedData>>>,

    max_block_level: BlockLevel,
    genesis_hash: Hash,
    aux_pow_activation: ForkActivation,
    pruning_proof_m: u64,
    anticone_finalization_depth: ForkedParam<u64>,
    ghostdag_k: ForkedParam<KType>,
    /// SEDRA (security back-port, upstream 91bae3d0): bounds the direct parents of proof headers, which bypass ordinary
    /// header validation (and keeps the antichain check below linear in practice)
    max_block_parents: u8,

    is_consensus_exiting: Arc<AtomicBool>,
}

/// SEDRA (security back-port, upstream 07ea553d): proof and trusted scores above this are rejected (overflow guard)
pub(super) const IMPORT_SCORE_LIMIT: u64 = u64::MAX / 2;

pub(super) fn validate_header_scores(header: &Header) -> Result<(), PruningImportError> {
    if header.blue_score >= IMPORT_SCORE_LIMIT {
        return Err(PruningImportError::BlueScoreTooLarge(header.hash, header.blue_score, IMPORT_SCORE_LIMIT));
    }
    if header.daa_score >= IMPORT_SCORE_LIMIT {
        return Err(PruningImportError::DaaScoreTooLarge(header.hash, header.daa_score, IMPORT_SCORE_LIMIT));
    }
    Ok(())
}

/// SEDRA (security back-port, upstream 6a2253b0): ORIGIN is a virtual hash and can never be a real parent
pub(super) fn check_no_origin_parent(header: &Header) -> Result<(), PruningImportError> {
    if header.parents_by_level.iter().any(|parents| parents.contains(&blockhash::ORIGIN)) {
        return Err(RuleError::OriginParent.into());
    }
    Ok(())
}

/// SEDRA (security back-port, upstream 91bae3d0): the known parents of a proof header must be an antichain before
/// GHOSTDAG builds their merge set
pub(super) fn check_proof_parents_antichain(
    header: Hash,
    level: BlockLevel,
    parents: &[Hash],
    reachability_store: &(impl ReachabilityStoreReader + ?Sized),
) -> Result<(), PruningImportError> {
    let is_ancestor = |ancestor: Hash, descendant: Hash| {
        crate::processes::reachability::inquirer::is_dag_ancestor_of(reachability_store, ancestor, descendant)
            .map_err(|err| PruningImportError::PruningProofReachabilityError(header, level, err.to_string()))
    };
    for (parent_a, parent_b) in parents.iter().copied().tuple_combinations() {
        if is_ancestor(parent_a, parent_b)? || is_ancestor(parent_b, parent_a)? {
            return Err(PruningImportError::PruningProofInvalidParentsRelation(header, parent_a, parent_b, level));
        }
    }
    Ok(())
}

impl PruningProofManager {
    /// SEDRA (security back-port, upstream 91bae3d0)
    pub(super) fn check_header_direct_parents(&self, header: &Header) -> Result<(), PruningImportError> {
        let count = header.direct_parents().len();
        if count == 0 && header.hash != self.genesis_hash {
            return Err(PruningImportError::NonGenesisParentlessHeader(header.hash));
        }
        if count > self.max_block_parents as usize {
            return Err(RuleError::TooManyParents(count, self.max_block_parents as usize).into());
        }
        Ok(())
    }

    /// SEDRA (M10): the merged-mining rule for a header (SIP-0001 §4.7: pruning-proof levels use the same dual rule).
    fn aux_rule(&self, header: &Header) -> AuxRule {
        AuxRule::new(self.aux_pow_activation.is_active(header.daa_score), self.genesis_hash)
    }

    /// SEDRA (M10): block level as at acceptance: from the parent's work for a merged-mined block. The native-only
    /// calculation would give such a block a far lower level and reject valid proofs.
    pub(crate) fn calc_block_level(&self, header: &Header) -> BlockLevel {
        calc_block_level_check_pow_gated(header, self.max_block_level, header.aux_pow.as_deref(), self.aux_rule(header)).0
    }

    #[allow(clippy::too_many_arguments)]
    pub fn new(
        db: Arc<DB>,
        storage: &Arc<ConsensusStorage>,
        parents_manager: DbParentsManager,
        reachability_service: MTReachabilityService<DbReachabilityStore>,
        ghostdag_manager: DbGhostdagManager,
        traversal_manager: DbDagTraversalManager,
        window_manager: DbWindowManager,
        max_block_level: BlockLevel,
        genesis_hash: Hash,
        aux_pow_activation: ForkActivation,
        pruning_proof_m: u64,
        anticone_finalization_depth: ForkedParam<u64>,
        ghostdag_k: ForkedParam<KType>,
        max_block_parents: u8,
        is_consensus_exiting: Arc<AtomicBool>,
    ) -> Self {
        Self {
            db,
            headers_store: storage.headers_store.clone(),
            reachability_store: storage.reachability_store.clone(),
            reachability_relations_store: storage.reachability_relations_store.clone(),
            reachability_service,
            ghostdag_store: storage.ghostdag_store.clone(),
            relations_stores: storage.relations_stores.clone(),
            pruning_point_store: storage.pruning_point_store.clone(),
            past_pruning_points_store: storage.past_pruning_points_store.clone(),
            virtual_stores: storage.virtual_stores.clone(),
            body_tips_store: storage.body_tips_store.clone(),
            headers_selected_tip_store: storage.headers_selected_tip_store.clone(),
            selected_chain_store: storage.selected_chain_store.clone(),
            depth_store: storage.depth_store.clone(),
            pruning_samples_store: storage.pruning_samples_store.clone(),

            traversal_manager,
            window_manager,
            parents_manager,

            cached_proof: Mutex::new(None),
            cached_anticone: Mutex::new(None),

            max_block_level,
            max_block_parents,
            genesis_hash,
            aux_pow_activation,
            pruning_proof_m,
            anticone_finalization_depth,
            ghostdag_k,
            ghostdag_manager,

            is_consensus_exiting,

            level_relations_services: (0..=max_block_level)
                .map(|level| MTRelationsService::new(storage.relations_stores.clone().clone(), level))
                .collect_vec(),
        }
    }

    pub fn import_pruning_points(&self, pruning_points: &[Arc<Header>]) -> PruningImportResult<()> {
        let unique_count = pruning_points.iter().map(|h| h.hash).unique().count();
        if unique_count < pruning_points.len() {
            return Err(PruningImportError::DuplicatedPastPruningPoints(pruning_points.len() - unique_count));
        }
        for (i, header) in pruning_points.iter().enumerate() {
            self.past_pruning_points_store.set(i as u64, header.hash).unwrap();

            if i > 0 {
                let prev_blue_score = pruning_points[i - 1].blue_score;
                // This is a sufficient condition for running expected pruning point algo (v2)
                // over blocks B s.t. pruning point ∈ chain(B) w/o a risk of not converging
                if prev_blue_score >= header.blue_score {
                    return Err(PruningImportError::InconsistentPastPruningPoints(i - 1, i, prev_blue_score, header.blue_score));
                }
                // Store the i-1 pruning point as the last pruning sample from POV of the i'th pruning point.
                // If this data is inconsistent, then blocks above the pruning point will fail the expected
                // pruning point validation performed at are_pruning_points_in_valid_chain
                self.pruning_samples_store.insert(header.hash, pruning_points[i - 1].hash).unwrap();
            }

            if self.headers_store.has(header.hash).unwrap() {
                continue;
            }

            let block_level = self.calc_block_level(header);
            self.headers_store.insert(header.hash, header.clone(), block_level).unwrap();
        }

        let new_pruning_point = pruning_points.last().unwrap().hash;
        info!("Setting {new_pruning_point} as the staging pruning point");

        let mut pruning_point_write = self.pruning_point_store.write();
        let mut batch = WriteBatch::default();
        pruning_point_write.set_batch(&mut batch, new_pruning_point, new_pruning_point, (pruning_points.len() - 1) as u64).unwrap();
        pruning_point_write.set_retention_checkpoint(&mut batch, new_pruning_point).unwrap();
        pruning_point_write.set_retention_period_root(&mut batch, new_pruning_point).unwrap();
        self.db.write(batch).unwrap();
        drop(pruning_point_write);

        Ok(())
    }

    // Used in apply and validate
    fn estimate_proof_unique_size(&self, proof: &PruningPointProof) -> usize {
        let approx_history_size = proof[0][0].daa_score;
        let approx_unique_full_levels = f64::log2(approx_history_size as f64 / self.pruning_proof_m as f64).max(0f64) as usize;
        proof.iter().map(|l| l.len()).sum::<usize>().min((approx_unique_full_levels + 1) * self.pruning_proof_m as usize)
    }

    // Used in build and validate
    fn block_at_depth(
        &self,
        ghostdag_store: &impl GhostdagStoreReader,
        high: Hash,
        depth: u64,
    ) -> Result<Hash, PruningProofManagerInternalError> {
        let high_gd = ghostdag_store
            .get_compact_data(high)
            .map_err(|err| PruningProofManagerInternalError::BlockAtDepth(format!("high: {high}, depth: {depth}, {err}")))?;
        let mut current_gd = high_gd;
        let mut current = high;
        while current_gd.blue_score + depth >= high_gd.blue_score {
            if current_gd.selected_parent.is_origin() {
                break;
            }
            let prev = current;
            current = current_gd.selected_parent;
            current_gd = ghostdag_store.get_compact_data(current).map_err(|err| {
                PruningProofManagerInternalError::BlockAtDepth(format!(
                    "high: {}, depth: {}, current: {}, high blue score: {}, current blue score: {}, {}",
                    high, depth, prev, high_gd.blue_score, current_gd.blue_score, err
                ))
            })?;
        }
        Ok(current)
    }

    /// Returns the k + 1 chain blocks below this hash (inclusive). If data is missing
    /// the search is halted and a partial chain is returned.
    ///
    /// The returned hashes are guaranteed to have GHOSTDAG data
    pub(crate) fn get_ghostdag_chain_k_depth(&self, hash: Hash, ghostdag_k: KType) -> Vec<Hash> {
        let mut hashes = Vec::with_capacity(ghostdag_k as usize + 1);
        let mut current = hash;
        for _ in 0..=ghostdag_k {
            hashes.push(current);
            let Some(parent) = self.ghostdag_store.get_selected_parent(current).unwrap_option() else {
                break;
            };
            if parent == self.genesis_hash || parent == blockhash::ORIGIN {
                break;
            }
            current = parent;
        }
        hashes
    }

    pub(crate) fn calculate_pruning_point_anticone_and_trusted_data(
        &self,
        pruning_point: Hash,
        virtual_parents: impl Iterator<Item = Hash>,
    ) -> PruningPointTrustedData {
        let anticone = self
            .traversal_manager
            .anticone(pruning_point, virtual_parents, None)
            .expect("no error is expected when max_traversal_allowed is None");
        let mut anticone = self.ghostdag_manager.sort_blocks(anticone);
        anticone.insert(0, pruning_point);

        let mut daa_window_blocks = BlockHashMap::new();
        let mut ghostdag_blocks = BlockHashMap::new();

        // [Crescendo]: get ghostdag k based on the pruning point's DAA score. The off-by-one of not going by selected parent
        // DAA score is not important here as we simply increase K one block earlier which is more conservative (saving/sending more data)
        let ghostdag_k = self.ghostdag_k.get(self.headers_store.get_daa_score(pruning_point).unwrap());

        // PRUNE SAFETY: called either via consensus under the prune guard or by the pruning processor (hence no pruning in parallel)

        for anticone_block in anticone.iter().copied() {
            let ghostdag = self.ghostdag_store.get_data(anticone_block).unwrap();
            let window = self.window_manager.block_window(&ghostdag, WindowType::DifficultyWindow).unwrap();
            let cover = self.window_manager.consecutive_cover_for_window(ghostdag, &window);

            for hash in cover {
                if let Entry::Vacant(e) = daa_window_blocks.entry(hash) {
                    e.insert(TrustedHeader {
                        header: self.headers_store.get_header(hash).unwrap(),
                        ghostdag: (&*self.ghostdag_store.get_data(hash).unwrap()).into(),
                    });
                }
            }

            let ghostdag_chain = self.get_ghostdag_chain_k_depth(anticone_block, ghostdag_k);
            for hash in ghostdag_chain {
                if let Entry::Vacant(e) = ghostdag_blocks.entry(hash) {
                    let ghostdag = self.ghostdag_store.get_data(hash).unwrap();
                    e.insert((&*ghostdag).into());

                    // We fill `ghostdag_blocks` only for kaspad-go legacy reasons, but the real set we
                    // send is `daa_window_blocks` which represents the full trusted sub-DAG in the antifuture
                    // of the pruning point which kaspad-rust nodes expect to get when synced with headers proof
                    if let Entry::Vacant(e) = daa_window_blocks.entry(hash) {
                        e.insert(TrustedHeader {
                            header: self.headers_store.get_header(hash).unwrap(),
                            ghostdag: (&*ghostdag).into(),
                        });
                    }
                }
            }
        }

        // We traverse the DAG in the past of the pruning point and its anticone in order to make sure
        // that the sub-DAG we share (which contains the union of DAA windows), is contiguous and includes
        // all blocks between the pruning point and the DAA window blocks. This is crucial for the syncee
        // to be able to build full reachability data of the sub-DAG and to actually validate that only the
        // claimed anticone is indeed the pp anticone and all the rest of the blocks are in the pp past.

        // We use the min blue-work in order to identify where the traversal can halt
        let min_blue_work = daa_window_blocks.values().map(|th| th.header.blue_work).min().expect("non empty");
        let mut queue = VecDeque::from_iter(anticone.iter().copied());
        let mut visited = BlockHashSet::from_iter(queue.iter().copied().chain(std::iter::once(blockhash::ORIGIN))); // Mark origin as visited to avoid processing it
        while let Some(current) = queue.pop_front() {
            if let Entry::Vacant(e) = daa_window_blocks.entry(current) {
                let header = self.headers_store.get_header(current).unwrap();
                if header.blue_work < min_blue_work {
                    continue;
                }
                let ghostdag = (&*self.ghostdag_store.get_data(current).unwrap()).into();
                e.insert(TrustedHeader { header, ghostdag });
            }
            let parents = self.relations_stores.read()[0].get_parents(current).unwrap();
            for parent in parents.iter().copied() {
                if visited.insert(parent) {
                    queue.push_back(parent);
                }
            }
        }

        PruningPointTrustedData {
            anticone,
            daa_window_blocks: daa_window_blocks.into_values().collect_vec(),
            ghostdag_blocks: ghostdag_blocks.into_iter().map(|(hash, ghostdag)| TrustedGhostdagData { hash, ghostdag }).collect_vec(),
        }
    }

    pub fn get_pruning_point_proof(&self) -> Arc<PruningPointProof> {
        let pp = self.pruning_point_store.read().pruning_point().unwrap();
        let mut cache_lock = self.cached_proof.lock();
        if let Some(cache) = cache_lock.clone() {
            if cache.pruning_point == pp {
                return cache.data;
            }
        }
        let proof = Arc::new(self.build_pruning_point_proof(pp));
        info!(
            "Built headers proof with overall {} headers ({} unique)",
            proof.iter().map(|l| l.len()).sum::<usize>(),
            proof.iter().flatten().unique_by(|h| h.hash).count()
        );
        cache_lock.replace(CachedPruningPointData { pruning_point: pp, data: proof.clone() });
        proof
    }

    pub fn get_pruning_point_anticone_and_trusted_data(&self) -> ConsensusResult<Arc<PruningPointTrustedData>> {
        let pp = self.pruning_point_store.read().pruning_point().unwrap();
        if pp == self.genesis_hash {
            return Err(ConsensusError::GeneralOwned(format!("local pruning point is genesis {}", pp)));
        }
        let mut cache_lock = self.cached_anticone.lock();
        if let Some(cache) = cache_lock.clone() {
            if cache.pruning_point == pp {
                return Ok(cache.data);
            }
        }

        let virtual_state = self.virtual_stores.read().state.get().unwrap();
        let pp_bs = self.headers_store.get_blue_score(pp).unwrap();

        // [Crescendo]: use pruning point DAA score for activation. This means that only after sufficient time
        // post activation we will require the increased finalization depth
        let pruning_point_daa_score = self.headers_store.get_daa_score(pp).unwrap();

        // The anticone is considered final only if the pruning point is at sufficient depth from virtual
        if virtual_state.ghostdag_data.blue_score >= pp_bs + self.anticone_finalization_depth.get(pruning_point_daa_score) {
            let anticone = Arc::new(self.calculate_pruning_point_anticone_and_trusted_data(pp, virtual_state.parents.iter().copied()));
            cache_lock.replace(CachedPruningPointData { pruning_point: pp, data: anticone.clone() });
            Ok(anticone)
        } else {
            Err(ConsensusError::PruningPointInsufficientDepth)
        }
    }
}

/// SEDRA (security back-ports from rusty-kaspa v2.3.0): the pruning proof import helpers
#[cfg(test)]
mod sedra_proof_import_checks_tests {
    use super::*;
    use crate::{model::stores::reachability::MemoryReachabilityStore, processes::reachability::tests::TreeBuilder};

    #[test]
    fn sedra_proof_parents_must_be_an_antichain() {
        // origin -> a -> b, origin -> c (a tree is enough: parents are compared pairwise by reachability)
        let (a, b, c) = (Hash::from_u64_word(1), Hash::from_u64_word(2), Hash::from_u64_word(3));
        let mut store = MemoryReachabilityStore::new();
        TreeBuilder::new(&mut store).init().add_block(a, blockhash::ORIGIN).add_block(b, a).add_block(c, blockhash::ORIGIN);
        let h = Hash::from_u64_word(9);
        assert!(check_proof_parents_antichain(h, 0, &[b, c], &store).is_ok());
        assert!(check_proof_parents_antichain(h, 0, &[a], &store).is_ok());
        assert!(matches!(
            check_proof_parents_antichain(h, 3, &[a, b], &store),
            Err(PruningImportError::PruningProofInvalidParentsRelation(x, p1, p2, 3)) if x == h && p1 == a && p2 == b
        ));
        assert!(matches!(
            check_proof_parents_antichain(h, 0, &[b, c, a], &store),
            Err(PruningImportError::PruningProofInvalidParentsRelation(..))
        ));
    }

    #[test]
    fn sedra_proof_header_scores_and_origin_parent() {
        let mut header = Header::from_precomputed_hash(Hash::from_u64_word(5), vec![Hash::from_u64_word(4)]);
        header.blue_score = IMPORT_SCORE_LIMIT - 1;
        header.daa_score = IMPORT_SCORE_LIMIT - 1;
        assert!(validate_header_scores(&header).is_ok());
        assert!(check_no_origin_parent(&header).is_ok());
        header.blue_score = IMPORT_SCORE_LIMIT;
        assert!(matches!(validate_header_scores(&header), Err(PruningImportError::BlueScoreTooLarge(..))));
        header.blue_score = 0;
        header.daa_score = u64::MAX;
        assert!(matches!(validate_header_scores(&header), Err(PruningImportError::DaaScoreTooLarge(..))));
        header.parents_by_level = vec![vec![Hash::from_u64_word(4)], vec![blockhash::ORIGIN]];
        assert!(matches!(check_no_origin_parent(&header), Err(PruningImportError::PruningImportRuleError(RuleError::OriginParent))));
    }
}
