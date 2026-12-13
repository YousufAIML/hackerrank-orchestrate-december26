"""Conservative cues for explicitly requested creative analysis."""
import re


CREATIVE_REQUEST = re.compile(
    r"\b(?:recommend|draft|write|identify|read|inspect|specify|sketch)\b[^.!?]{0,120}"
    r"\b(?:creative|copy|image|still|framing|message|opening|sentence|video)\b", re.I)
PEER_REQUEST = re.compile(r"\b(?:peer|competitor)\b[^.!?]{0,60}\b(?:creative|ad|image|video)\b", re.I)


def creative_requested(question: str) -> bool:
    return bool(CREATIVE_REQUEST.search(question))


def peer_requested(question: str) -> bool:
    return bool(PEER_REQUEST.search(question))
