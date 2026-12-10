"""Route nonfatal diagnostics to the instance or the process log."""
import logging


def report_problem(sink, source: str, detail: str) -> None:
    if sink is not None:
        try:
            sink(source, detail)
            return
        except Exception as exc:
            detail += f" (ошибка записи диагностики: {type(exc).__name__})"
    logging.getLogger(source).warning("%s", detail)
