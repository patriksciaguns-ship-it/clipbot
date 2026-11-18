import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("tune", Path(__file__).parents[1] / "scripts" / "tune_thresholds.py")
tune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tune)


def test_best_cutoff_separates_classes():
    cut, kept, dropped = tune.best_cutoff(approved=[7, 8, 9], rejected=[5, 6, 6.5])
    assert cut == 7 and kept == 3 and dropped == 3
