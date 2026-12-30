"""Batch-splitting helpers for CR automation task pipelines.

Splits CR identifier lists (or integer ranges of CR indices) into smaller
batches for task worker loops. Imported as ``bm`` (or ``cbm`` in
``niam_ticket_generation_tasks.py``) by ``bpms_cr_hygiene_checks``,
``install_test_plan_downloads``, ``cr_hygiene_checks``,
``mop_attachment_approvals`` and ``Night_Execution.services`` (and via
``batch_methods`` imports in NIAM task modules).

Key constraints:
- Pure in-memory list slicing; no Playwright, Excel, COM or DB calls.
- Fixed batch sizes: 10 items per CR batch, 3 indices per length-based batch.
"""


import traceback
from typing import List, Tuple, AnyStr, Any


def batch_maker(total_cr_list: List[str]):
    """Split a list of CR identifiers into batches of 10.

    Order is preserved and the final batch contains any remaining 1-10 items.

    Args:
        total_cr_list (List[str]): CR identifiers to partition.

    Returns:
        List[List[str]]: List of non-empty sublists of length <= 10; ``[]`` when
            ``total_cr_list`` is empty.
    """
    batch_size = 10
    batches = [
        total_cr_list[i : i + batch_size]
        for i in range(0, len(total_cr_list), batch_size)
    ]
    return batches


def batch_maker_based_on_len(length: int):
    """Build batches of integer indices ``0 .. length-1`` in groups of 3.

    Args:
        length (int): Exclusive upper bound of the index range. Zero or negative
            values produce an empty list.

    Returns:
        List[List[int]]: Sublists of indices of size 3 (last sublist may be shorter).
    """
    batch_size = 3
    list_ = list(range(0, length))
    
    batches = [
        list_[i:i+batch_size]
        for i in range(0, length, batch_size)
    ]
    return batches


def main_method(input, logs, *args) -> Tuple[bool, List[List[AnyStr]] | None, List[AnyStr]]:
    """Dispatch batch creation for a CR list or integer length and report a flag.

    Lists/tuples are delegated to ``batch_maker`` (batch size 10); integers are
    delegated to ``batch_maker_based_on_len`` (index batch size 3). ``flag`` is
    ``True`` only when ``result`` is non-empty, so an empty list or ``0`` returns
    ``flag=False`` with ``result=[]``. ``args`` is accepted and ignored.

    Args:
        input: CR list/tuple or integer length.
        logs (List): Log accumulator list passed through unchanged (not appended to).

    Returns:
        Tuple[bool, List[List[AnyStr]] | None, List]: ``(flag, result, logs)``.
            ``result`` is ``None`` when ``input`` is neither a list/tuple nor an int.

    Raises:
        Exception (intended): The ``except Exception:`` block re-raises after logging,
            but it references ``e`` which is never bound (``except Exception:``
            has no ``as e``). If an exception reaches that handler, Python raises
            ``NameError`` for ``e`` and masks the original exception.
    """
    flag = False
    result = None
    try:
        if isinstance(input, (list, tuple)):
            result = batch_maker(input)
        
        if isinstance(input, int):
            result = batch_maker_based_on_len(input)
        
        if result:
            flag = True

    except Exception:
        logs.append(
            (
                # NameError if entered: bare 'except Exception:' does not bind 'e'.
                f"{e.__class__.__name__}",
                f"{traceback.format_exc()}",
                f"{e}",
            )
        )
        raise

    return flag, result, logs
    