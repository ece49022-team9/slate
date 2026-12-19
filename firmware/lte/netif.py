import subprocess
from pathlib import Path

Import("env")

project = Path(env.subst("$PROJECT_DIR"))
out = project / ".pio" / "slate-netif"
out.mkdir(parents=True, exist_ok=True)
subprocess.run(
    ["bash", project / "lte/upstream.sh", project / ".pio/NoModem", out], check=True
)
components = out / "components"
source = (components / "lte_netif/lte_netif.c").read_text()


def section(start, end):
    offset = source.index(start)
    return source[offset : source.index(end, offset)]


driver = (
    source[: source.index('#include "lte_ue_priv.h"')]
    + section("#if CONFIG_FREERTOS_HZ", "static void post(")
    + section(
        "static err_t lte_output(", "static const struct esp_netif_netstack_config"
    )
    + """
static esp_netif_recv_ret_t slate_input(void *h, void *buffer, size_t len, void *eb) {
    esp_err_t result = lte_netif_input(h, buffer, len, eb);
    (void)result;
    return ESP_NETIF_OPTIONAL_RETURN_CODE(result);
}
"""
    + section(
        "static const struct esp_netif_netstack_config", "static struct packet out;"
    ).replace(".input_fn = lte_netif_input", ".input_fn = slate_input")
    + "(void)buffer; (void)len; return ESP_ERR_NOT_ALLOWED;\n}\n"
    + section("static esp_err_t lte_post_attach(", "/* The radio side")
    + section("esp_netif_t *lte_netif_create(", "/* The link ended")
    + section("esp_err_t lte_netif_start(", " else if (!s3_softsim_loaded())")
    + " else { ret = ESP_ERR_INVALID_STATE; }\nrelease(); return ret;\n}\n"
)
if "ret = ESP_ERR_NOT_ALLOWED;" not in driver or "radio_task(" in driver:
    raise ValueError("Expected NoModem's disabled start path")
(out / "slate_netif.inc").write_text(driver)
env.Append(
    CPPPATH=[
        str(out),
        str(components / "lte_netif/include"),
        str(components / "lte_ue/include"),
    ]
)
