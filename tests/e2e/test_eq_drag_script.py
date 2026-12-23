"""eq_drag.js on a bare page, for load orders the Gradio app only sometimes produces."""

from __future__ import annotations

from importlib.resources import files

import pytest

pytestmark = pytest.mark.e2e

# Gradio runs js_on_load as the body of a function with these parameters.
RUN_SCRIPT = """source => {
    const element = document.querySelector('#controller');
    const handles = [{band: 0, frequency: 1000, gain: 0, q: 1, type: 'Peak', enabled: true, selected: true}];
    const props = {value: JSON.stringify({handles})};
    new Function('element', 'trigger', 'props', 'server', 'upload', 'watch', source)(
        element, () => {}, props, {}, () => {}, () => {});
}"""

ADD_PLOT_CONTAINER = """() => {
    const host = document.createElement('div');
    host.id = 'response-main';
    document.body.append(host);
}"""

# As much of a rendered Plotly graph as the script reads.
ADD_PLOT = """() => {
    const plot = document.createElement('div');
    plot.className = 'js-plotly-plot';
    const axis = (range, length) => ({range, _offset: 0, _length: length,
        l2p: value => (value - range[0]) / (range[1] - range[0]) * length});
    plot._fullLayout = {xaxis: axis([1, 4.3], 800), yaxis: axis([-20, 20], 400)};
    document.querySelector('#response-main').append(plot);
}"""


@pytest.mark.parametrize("container_first", [True, False], ids=["container-first", "script-first"])
def test_handles_appear_when_the_plot_is_built_after_the_script_runs(container_first: bool) -> None:
    sync_api = pytest.importorskip("playwright.sync_api", reason="install the e2e dependency group")
    source = files("sinbosen_la548").joinpath("eq_drag.js").read_text()
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content('<div id="controller"><p class="drag-message"></p></div>')
            if container_first:
                page.evaluate(ADD_PLOT_CONTAINER)
            page.evaluate(RUN_SCRIPT, source)
            if not container_first:
                page.evaluate(ADD_PLOT_CONTAINER)
            page.evaluate(ADD_PLOT)
            handle = page.locator('#response-main .eq-handle-overlay g[data-band="0"]')
            sync_api.expect(handle).to_have_count(1, timeout=5000)
        finally:
            browser.close()
