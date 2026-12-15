//! Store ownership: `.docrag-owner` markers in md, raw and archive (`<role> <32 hex>\n`), the first claim through
//! `md/.claim.json`, the `.owner.lock` files of raw and archive, and `DOCRAG_EXPECTED_STORE_ID`.

use super::{Result, Roots};

/// Check that md, raw and archive belong to one store. With `claim` (only under md's writer lock), write the
/// missing markers, through `.claim.json` so an interrupted first claim can be finished.
pub fn ownership(roots: &Roots, claim: bool) -> Result<()> {
    todo!("{roots:?} {claim}")
}
