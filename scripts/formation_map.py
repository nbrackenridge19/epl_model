"""
Formation vocabulary shared by the ESPN lineup poller and the ESPN results ingest.

The model feature `formcd` (via v_team_match_rolling.formc) counts how many earlier matches this season a
team used the SAME formation string. Everything stored before the ESPN migration came from FBref, whose
vocabulary has no 3-4-2-1 or 4-3-2-1. ESPN uses both, so an unmapped ESPN string would split a team's count
across two spellings of the same shape and quietly distort formcd.

Rule (agreed): where ESPN and FBref disagree, FBref's vocabulary wins. Only the mappings that the FBref-era
history supports are listed. Any other ESPN string passes through unchanged, and the ingest report lists
every pass-through pair that still disagrees with a stored FBref value, so new ones are a deliberate decision.
"""

ESPN_TO_FBREF = {
    "3-4-2-1": "3-4-3",
    "4-3-2-1": "4-3-3",
}


def to_fbref_formation(f):
    """ESPN formation string -> FBref-style string. None/empty stays None."""
    if not f:
        return f
    f = str(f).strip()
    return ESPN_TO_FBREF.get(f, f)
