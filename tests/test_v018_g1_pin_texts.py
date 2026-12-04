"""Boundary declarations are checked independently from G3's generic URL-identity migration."""
import pytest

from tests import test_v014_pins as P14
from tests import test_v016_pins as P16


@pytest.mark.parametrize("version", [14, 16])
def test_old_release_text_corpora_have_only_declared_link_boundary_changes(version, og_tmp, child_env):
    pin = P14 if version == 14 else P16
    if version == 14:
        links = pin.route_links()
        texts = pin.route_texts(links)
    else:
        links, texts = pin.route_inputs()
    run = pin.run_pin if version == 14 else pin.run_both
    old, new = run("routes", {"links": links, "texts": texts}, og_tmp, child_env)
    problems, _counts = pin.routes_problems(old, new, links, texts)
    text_problems = [p for p in problems if p.startswith("extract_urls(")]
    assert not text_problems, text_problems[:10]
