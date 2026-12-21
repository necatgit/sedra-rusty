//!
//! Model structures which are related to IBD pruning point syncing logic. These structures encode
//! a specific syncing protocol and thus do not belong within consensus core.
//!

use kaspa_consensus_core::{
    block::Block,
    blockhash::ORIGIN,
    trusted::{TrustedBlock, TrustedGhostdagData, TrustedHeader},
    BlockHashMap, HashMapCustomHasher,
};

use crate::common::ProtocolError;

/// A package of *semi-trusted data* used by a syncing node in order to build
/// the sub-DAG in the anticone and in the recent past of the synced pruning point
pub struct TrustedDataPackage {
    pub daa_window: Vec<TrustedHeader>,
    pub ghostdag_window: Vec<TrustedGhostdagData>,
}

impl TrustedDataPackage {
    pub fn new(daa_window: Vec<TrustedHeader>, ghostdag_window: Vec<TrustedGhostdagData>) -> Self {
        Self { daa_window, ghostdag_window }
    }

    /// Returns the trusted set -- a sub-DAG in the anti-future of the pruning point which contains
    /// all the blocks and ghostdag data needed in order to validate the headers in the future of
    /// the pruning point
    pub fn build_trusted_subdag(self, entries: Vec<TrustedDataEntry>) -> Result<Vec<TrustedBlock>, ProtocolError> {
        let mut blocks = Vec::with_capacity(entries.len());
        // SEDRA (security back-port, upstream 5144b82f): keep each block's blue work so that the selected-parent
        // links can be checked to strictly decrease in blue work (a cycle would otherwise reach GHOSTDAG)
        let mut blue_work_by_hash = BlockHashMap::new();
        let mut map = BlockHashMap::new();

        for th in self.ghostdag_window.iter() {
            map.insert(th.hash, th.ghostdag.clone());
        }

        for th in self.daa_window.iter() {
            map.insert(th.header.hash, th.ghostdag.clone());
        }

        for entry in entries {
            let block = entry.block;
            if !blue_work_by_hash.contains_key(&block.hash()) {
                if let Some(ghostdag) = map.get(&block.hash()) {
                    blue_work_by_hash.insert(block.hash(), ghostdag.blue_work);
                    blocks.push(TrustedBlock::new(block, ghostdag.clone()));
                } else {
                    return Err(ProtocolError::Other("missing ghostdag data for some trusted entries"));
                }
            }
        }

        for th in self.daa_window.iter() {
            if !blue_work_by_hash.contains_key(&th.header.hash) {
                blue_work_by_hash.insert(th.header.hash, th.ghostdag.blue_work);
                blocks.push(TrustedBlock::new(Block::from_header_arc(th.header.clone()), th.ghostdag.clone()));
            }
        }

        // Prune all missing ghostdag mergeset blocks. If due to this prune data becomes insufficient, future
        // IBD blocks will not validate correctly which will lead to a rule error and peer disconnection
        for tb in blocks.iter_mut() {
            tb.ghostdag.mergeset_blues.retain(|h| blue_work_by_hash.contains_key(h));
            tb.ghostdag.mergeset_reds.retain(|h| blue_work_by_hash.contains_key(h));
            tb.ghostdag.blues_anticone_sizes.retain(|k, _| blue_work_by_hash.contains_key(k));
            if let Some(parent_blue_work) = blue_work_by_hash.get(&tb.ghostdag.selected_parent) {
                // A selected-parent chain must strictly decrease in blue work.
                if *parent_blue_work >= tb.ghostdag.blue_work {
                    return Err(ProtocolError::Other("trusted GHOSTDAG selected parent does not have lower blue work"));
                }
            } else {
                tb.ghostdag.selected_parent = ORIGIN;
            }
        }

        // Topological sort
        blocks.sort_by(|a, b| a.block.header.blue_work.cmp(&b.block.header.blue_work));

        Ok(blocks)
    }
}

/// A block with DAA/Ghostdag indices corresponding to data location within a `TrustedDataPackage`
pub struct TrustedDataEntry {
    pub block: Block,
    pub daa_window_indices: Vec<u64>,
    pub ghostdag_window_indices: Vec<u64>,
    //
    // Rust rewrite note: the indices fields are no longer needed with the way the pruning point anti-future
    // is maintained now. Meaning we simply build this sub-DAG in a way that the usual traversal operations will
    // return the correct blocks/data without the need for explicitly provided indices.
    //
}

impl TrustedDataEntry {
    pub fn new(block: Block, daa_window_indices: Vec<u64>, ghostdag_window_indices: Vec<u64>) -> Self {
        Self { block, daa_window_indices, ghostdag_window_indices }
    }
}

/// SEDRA (security back-port, upstream 5144b82f)
#[cfg(test)]
mod sedra_trusted_cycle_tests {
    use super::*;
    use kaspa_consensus_core::{header::Header, trusted::ExternalGhostdagData, BlueWorkType};
    use kaspa_hashes::Hash;

    fn entry(hash: Hash) -> TrustedDataEntry {
        TrustedDataEntry {
            block: Block::from_header(Header::from_precomputed_hash(hash, vec![])),
            daa_window_indices: vec![],
            ghostdag_window_indices: vec![],
        }
    }

    fn gd(hash: Hash, selected_parent: Hash, blue_work: u64) -> TrustedGhostdagData {
        TrustedGhostdagData::new(
            hash,
            ExternalGhostdagData {
                blue_score: blue_work,
                blue_work: BlueWorkType::from_u64(blue_work),
                selected_parent,
                mergeset_blues: vec![],
                mergeset_reds: vec![],
                blues_anticone_sizes: Default::default(),
            },
        )
    }

    #[test]
    fn sedra_trusted_selected_parent_must_have_less_blue_work() {
        let (a, b) = (Hash::from_u64_word(1), Hash::from_u64_word(2));
        // a <- b, blue work rising along the chain: accepted
        let ok = TrustedDataPackage::new(vec![], vec![gd(a, ORIGIN, 10), gd(b, a, 20)]).build_trusted_subdag(vec![entry(a), entry(b)]);
        assert!(ok.is_ok());
        // a and b name each other as selected parent: a cycle, refused
        let cycle = TrustedDataPackage::new(vec![], vec![gd(a, b, 10), gd(b, a, 10)]).build_trusted_subdag(vec![entry(a), entry(b)]);
        assert!(cycle.is_err());
    }
}
