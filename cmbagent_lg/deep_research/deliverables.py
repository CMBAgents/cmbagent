"""Which steps of a replanned tail produce the task's final deliverable, and how to fit a tail
that is longer than the plan cap leaves room for.

`merge_plan` bounds the plan by `ctx.maximum_number_of_steps_in_plan`. It used to keep the first
`cap − completed` steps of a replanned tail and drop the rest with no record. The replanner's
last step is usually the one that assembles and writes the run's final output, so that step was
the one dropped: in one benchmark series of 47 replans, 24 tails were longer than the free slots
and 12 cuts removed the step that writes the answer file, leaving 8 runs with no answer at all.

`fit_tail` keeps the step(s) that produce the deliverable and drops from the middle instead:
  * the deliverables are the file names the main task asks to be written (`task_deliverables`:
    a file name governed by a base-form save- or assemble-type verb in its sentence, not under
    a prohibition; a description of the data, where save words say how existing files were
    made, names no deliverable);
  * a tail step produces one when its sub-task line or a bullet names it governed by such a
    verb (`produces_deliverable`). A step that names it only to read it or under a prohibition
    ("Do not touch `answer.json` here") does not;
  * with no such step (or no deliverable named by the task), the last step of the tail is kept
    in its place; with more such steps than slots, the earliest;
  * the remaining slots go to the earliest other steps of the tail, so the order of the plan is
    kept and the dropped steps are the ones between.
Every cut is returned with the dropped steps, for `adaptive_history` and the log.

Pattern matching on prose, like `self_debug.output_postcondition`, whose verb readings this
module reuses; a sentence it cannot read makes no step a deliverable step, and the last step is
kept.
"""

from __future__ import annotations

import re
from typing import List, NamedTuple, Optional, Sequence

from cmbagent_lg.self_debug.output_postcondition import (
    _LOAD_RE,
    _NEG_RE,
    _RESET_RE,
    _PARTICIPLE_RE,
    _SAVE_RE,
    _save_word_kind,
    _sentences,
)

# A file name with a common data, document or image extension, bare or after a directory.
_EXTENSIONS = (r"json|jsonl|csv|tsv|txt|md|rst|html|tex|pdf|png|jpe?g|svg|gif|npz|npy|parquet"
               r"|feather|arrow|h5|hdf5|nc|zarr|fits|pkl|pickle|ya?ml|toml|xml|xlsx?|dat|log"
               r"|sqlite|db|zip|gz|tar")
_FILE_RE = re.compile(
    r"(?<![\w.\-])(?:[\w.\-~]*/)*([\w][\w.\-]*\.(?:" + _EXTENSIONS + r"))(?![\w\-/])",
    re.IGNORECASE)

# Verbs that make a whole deliverable besides the save verbs: "assemble the final `a.json`".
_PRODUCE_RE = re.compile(
    r"\b(?:assembl(?:e|es|ed|ing)|compil(?:e|es|ing)|build(?:s|ing)?|fill(?:s|ing)?"
    r"|populat(?:e|es|ing)|finali[sz](?:e|es|ing)|emit(?:s|ting)?|deliver(?:s|ing)?"
    r"|re-?writ(?:e|es|ing)|re-?sav(?:e|es|ing)|regenerat(?:e|es|ing)|rebuild(?:s|ing)?)\b",
    re.IGNORECASE)


# In the main task only a directive counts: a verb in its base form ("Write the answer to
# `answer.json`", "save the table to `results.csv`"). A task text often embeds a description of
# its data, where save words describe how existing files were made ("output `inventory.json`",
# "stored as int64 in `a.h5`"); those files are inputs.
_DIRECTIVE_RE = re.compile(
    r"\b(?:save|write|store|export|produce|generate|create|assemble|compile|deliver|emit"
    r"|persist|dump|output(?=\s+(?:it|them|the|this|these|all|to|as|into)\b))\b",
    re.IGNORECASE)


def _negated(pre: str) -> bool:
    """Is the end of `pre` under a prohibition that no "but"/"then" has closed?"""
    neg = None
    for neg in _NEG_RE.finditer(pre):
        pass
    if neg is None:
        return False
    reset_end = max((m.end() for m in _RESET_RE.finditer(pre)), default=0)
    return neg.start() >= reset_end


# A verb makes the file only in a verb position: at the start of a clause or after a word
# that introduces a verb ("then assemble", "to build", "must write", "before writing"). In
# other positions a save word is a noun or a participle: "the persisted results store", "the
# values stored in `answer.json`".
_VERB_POSITION_RE = re.compile(
    r"(?:^|[,;:(\-–—•*]|\b(?:then|and|or|to|must|should|shall|will|can|also|finally|first"
    r"|please|before|after|by|when|while|only|now|always|next|lastly|we|you|it|script|step)\b)"
    r"\s*(?:[A-Za-z]+ly\s+)*$", re.IGNORECASE)
# What follows the verb and stands right before the file name says which way it goes: a
# source ("write the report from `a.json`") or a place ("save the code next to `a.json`")
# means the file is not the one being made.
_NOT_MADE_PREP_RE = re.compile(
    r"\b(?:(?P<other>from|using|out\s+of|based\s+on|next\s+to|beside|alongside|against|with"
    r"|than|like|containing|same(?:\s+\w+){1,3}\s+as|embedded\s+in)|to|into|in|as|at|under|onto"
    r"|inside|within)\b",
    re.IGNORECASE)


# A past participle makes the file only in the passive of a requirement ("must be written to
# `answer.json`"); elsewhere it describes a file ("saved result summaries, and `answer.json`").
_PASSIVE_RE = re.compile(r"\b(?:be|been|is|are|gets?)\s+(?:[A-Za-z]+ly\s+)*$", re.IGNORECASE)


def _produced_here(pre: str, directive: bool = False) -> bool:
    """Does the verb nearest before a file name (the end of `pre`) make it, rather than read it?
    With `directive`, only a base-form verb counts as making it (see `_DIRECTIVE_RE`)."""
    if _negated(pre):
        return False
    read = [m.end() for m in _LOAD_RE.finditer(pre)]
    read += [m.end() for m in _SAVE_RE.finditer(pre) if _save_word_kind(pre, m) == "read"]
    verbs = [_DIRECTIVE_RE] if directive else [_PRODUCE_RE, _SAVE_RE]
    make = [m.end() for rx in verbs for m in rx.finditer(pre)
            if _VERB_POSITION_RE.search(pre[:m.start()])
            and (rx is not _SAVE_RE or _save_word_kind(pre, m) == "save")
            and (not _PARTICIPLE_RE.fullmatch(m.group(0)) or _PASSIVE_RE.search(pre[:m.start()]))]
    if not make or max(make) <= max(read, default=-1):
        return False
    prep = None
    for prep in _NOT_MADE_PREP_RE.finditer(pre, max(make)):
        pass
    return prep is None or not prep.group("other")


def task_deliverables(main_task: Optional[str]) -> List[str]:
    """File names (basenames, first mention first) the main task asks to be written: "Write the
    answer as JSON to `/abs/run/answer.json`", "save the final table to results.csv"."""
    out: List[str] = []
    for sent in _sentences(main_task or ""):
        for m in _FILE_RE.finditer(sent):
            name = m.group(1)
            if name not in out and _produced_here(sent[:m.start()], directive=True):
                out.append(name)
    return out


def _step_texts(step) -> List[str]:
    texts = [getattr(step, "sub_task", "") or ""]
    texts += [b or "" for b in (getattr(step, "bullet_points", None) or [])]
    return [t for t in texts if isinstance(t, str) and t]


def produces_deliverable(step, names: Sequence[str]) -> bool:
    """Does the step's text name one of `names` as something it writes?"""
    if not names:
        return False
    wanted = {n.lower() for n in names}
    for text in _step_texts(step):
        for sent in _sentences(text):
            for m in _FILE_RE.finditer(sent):
                if m.group(1).lower() in wanted and _produced_here(sent[:m.start()]):
                    return True
    return False


class TailFit(NamedTuple):
    """`fit_tail`'s result. Each list holds `(index in the tail, step)`, in tail order."""

    kept: list
    dropped: list
    final: list          # the kept step(s) standing for the deliverable
    final_named: bool    # True: they name a deliverable; False: the tail's last step stood in


def fit_tail(tail: Sequence, slots: int, names: Sequence[str]) -> TailFit:
    """Fit `tail` into `slots` steps: keep the step(s) that produce a deliverable (else the last
    step), then the earliest other steps, and drop the ones between. Nothing is dropped when the
    tail fits."""
    indexed = list(enumerate(tail))
    slots = max(int(slots), 0)
    if len(indexed) <= slots:
        return TailFit(indexed, [], [], False)
    if slots == 0:
        return TailFit([], indexed, [], False)
    final = [(i, s) for i, s in indexed if produces_deliverable(s, names)]
    named = bool(final)
    if not final:
        final = [indexed[-1]]
    # More deliverable steps than slots: the earliest. A later step that names the file to
    # write it may be a report step that only places its own file next to it; the earliest is
    # the one that makes it.
    final = final[:slots]
    final_ix = {i for i, _ in final}
    others = [(i, s) for i, s in indexed if i not in final_ix][:slots - len(final)]
    kept_ix = final_ix | {i for i, _ in others}
    kept = [(i, s) for i, s in indexed if i in kept_ix]
    dropped = [(i, s) for i, s in indexed if i not in kept_ix]
    return TailFit(kept, dropped, final, named)
