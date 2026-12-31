"""The kernel's EDAC memory error counters: ce_count and ue_count of each controller mc<N> under
/sys/devices/system/edac/mc, as the kernel's admin-guide/RAS documents them."""

from __future__ import annotations

from pathlib import Path

EDAC_MC = Path("/sys/devices/system/edac/mc")
EDAC_NONE = "no memory controller listed"

EdacCounts = dict[str, tuple[int, int]]


def edac_counts(base: Path = EDAC_MC) -> EdacCounts | str:
    """Corrected and uncorrected error totals of each EDAC memory controller, or why they are not read."""
    try:
        controllers = sorted(path for path in base.iterdir() if path.name.startswith("mc") and path.is_dir())
    except OSError:
        return EDAC_NONE
    if not controllers:
        return EDAC_NONE
    counts: EdacCounts = {}
    for controller in controllers:
        try:
            counts[controller.name] = (
                int((controller / "ce_count").read_text()),
                int((controller / "ue_count").read_text()),
            )
        except (OSError, ValueError) as exc:
            return f"{controller.name} unreadable: {exc}"
    return counts
