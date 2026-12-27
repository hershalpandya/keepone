# Separate Store and Transfer responsibilities

A **Store** only owns single-location operations (availability, listing, hashing, free space, in-store move, quarantine, and single-store integrity verification). Cross-store movement and post-transfer verification live in a dedicated **Transfer** coordinator rather than as `store.copy_to(other)` methods. This avoids $N \times N$ coupling between provider subclasses and lets the coordinator pick the fastest safe transport (`Local → Local` buffered copy, `rclone copy` streaming when either side is rclone-backed, or a stream fallback for future non-rclone providers).

## Considered Options

- **Polymorphic `Store.copy_to(other_store)`**: simpler mental model at first, but each provider subclass would need to inspect the other side's type to choose fast-paths (e.g., `rclone` streaming for `OneDrive → GoogleDrive` or `Local → GoogleDrive`).

## Consequences

- Adding a new **Store** implementation only requires implementing the single-location contract (and optional `rclone_spec` for fast-path transfers).
- Post-transfer checks that require both endpoints (such as `rclone check --download` when providers share no hash algorithm) have one clear home in **Transfer**.
