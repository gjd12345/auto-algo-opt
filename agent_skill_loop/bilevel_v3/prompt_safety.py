"""Shared frozen benchmark name filter for release cards and search prompts."""

import re
import unicodedata


FROZEN_NAMES = re.compile(
    r"(?<![a-z0-9])(?:cvrplib|set[\s_-]+x|a\s*/\s*b\s*/\s*p|"
    r"blind[\s_-]+120|tsplib|weibull|bpplib|eoh[\s_-]*s[\s_-]+256|hard[\s_-]+large"
    r"|dev[\s_-]+24|select[\s_-]+64|sealed[\s_-]+seed[\s_-]+token"
    r"|cvrp[_-]v2[_-](?:dev|select)|tsp[_-]m31[_-](?:dev|select)"
    r"|cvrp[_-](?:select[_-]multiscale[_-]64|final[_-]accept[_-]120|hard[_-]large[_-]60)"
    r"|tsp[_-]quality[_-]independent[_-]72|obp[_-]stream[_-]independent[_-]60"
    r"|obp[_-]v2[_-](?:dev|select))(?![a-z0-9])",
    re.IGNORECASE,
)


def contains_frozen_name(text):
    return FROZEN_NAMES.search(unicodedata.normalize("NFKC", text)) is not None
