"""A plain helper sharing a model's name is not a second model (#401)."""

from pathlib import Path

from orm_lens.parser import scan_workspace


def test_plain_helpers_named_like_a_model_are_excluded(tmp_path: Path) -> None:
    models_dir = tmp_path / "shop" / "models"
    models_dir.mkdir(parents=True)
    (models_dir.parent / "__init__.py").touch()
    (models_dir / "__init__.py").touch()
    for name, content in {
        "book": ("from django.db import models\n\n"
                 "class Book(models.Model):\n    title = models.CharField(max_length=100)\n"),
        "plain": "class Book:\n    pass\n",
        "explicit": "class Book(object):\n    pass\n",
    }.items():
        (models_dir / f"{name}.py").write_text(content, encoding="utf-8")

    models = [model for app in scan_workspace(str(tmp_path)).apps for model in app.models]
    assert [Path(model.file_path).name for model in models] == ["book.py"]
    assert [field.name for field in models[0].fields] == ["title"]
