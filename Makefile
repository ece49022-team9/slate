.PHONY: setup check web cloud-setup cloud-deploy google-login setup-link home warm warm-status cloud-logs voice-deploy voice-check dashboard demo browser-view agent-setup agent-login agent agent-check browser browser-stop board firmware flash monitor pcb-check pins hear provision pair bench sim-setup sim sim-check sim-tft-check sim-voice screenshot device-code-check profile eval

FIRMWARE_ENV ?= slate-s3-voice-test
MODAL_PROFILE ?= sudarshan-1
APP ?= slate
MODAL := env -u MODAL_TOKEN_ID -u MODAL_TOKEN_SECRET -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy MODAL_PROFILE=$(MODAL_PROFILE) SLATE_APP=$(APP)
CLOUD_KEYS := doppler run --only-secrets OPENAI_API_KEY --only-secrets GEMINI_API_KEY --only-secrets PARALLEL_API_KEY --no-exit-on-missing-only-secrets --
INPUT ?= .local/voice-check.wav
ESP32_PORTS := $(wildcard /dev/cu.usbserial* /dev/cu.wchusbserial* /dev/cu.usbmodem* /dev/cu.SLAB_USBtoUART* /dev/ttyUSB* /dev/ttyACM*)
NATIVE_USB_ENVS := slate-s3 slate-s3-bringup slate-s3-voice-test-tft slate-s3-pcb slate-s3-pcb-power slate-s3-pcb-lte
NATIVE_PORTS := $(filter /dev/cu.usbmodem% /dev/ttyACM%,$(ESP32_PORTS))
NATIVE_CONSOLE := $(filter $(FIRMWARE_ENV),$(NATIVE_USB_ENVS))
CONSOLE_PORTS := $(if $(NATIVE_CONSOLE),$(NATIVE_PORTS),$(filter-out $(NATIVE_PORTS),$(ESP32_PORTS)))
ONLY = $(if $(filter 1,$(words $(1))),$(firstword $(1)))
PORT ?= $(or $(call ONLY,$(ESP32_PORTS)),$(call ONLY,$(CONSOLE_PORTS)))
WRONG_CONSOLE = $(if $(NATIVE_CONSOLE),$(filter-out /dev/cu.usbmodem% /dev/ttyACM%,$(PORT)),$(filter /dev/cu.usbmodem% /dev/ttyACM%,$(PORT)))
NEED_PORT = @test -n "$(PORT)" || (printf 'Expected one ESP32 serial port; found: %s. Pass PORT=<port>\n' "$(ESP32_PORTS)" >&2; exit 1)
NEED_WIFI = @test -n "$(SSID)" || (printf 'Pass SSID=<wifi name> PASSWORD=<wifi password>\n' >&2; exit 1)
ENTERPRISE_WIFI = $(if $(IDENTITY),--identity "$(IDENTITY)") $(if $(ANONYMOUS_IDENTITY),--anonymous-identity "$(ANONYMOUS_IDENTITY)") $(if $(CA_CERT),--ca-cert "$(CA_CERT)") $(if $(SERVER_DOMAIN),--server-domain "$(SERVER_DOMAIN)")
PIO := uv tool run --from pioarduino==6.2.0 pio
PIO_PYTHON := $(or $(PLATFORMIO_CORE_DIR),$(HOME)/.platformio)/penv/bin/python
BUILD := firmware/.pio/build/$(FIRMWARE_ENV)
SIM_CHECKS ?= breadboard mic display speaker device resources cloud_link ble_setup onboarding

setup:
	uv sync --locked
	npm --prefix web ci

check:
	@if grep -rnE 'Serial[0-9]*\.(print|println|printf|write)\b|serializeJson\([^)]*\bSerial[0-9]*\)' firmware/main | grep -v '^firmware/main/console\.cpp:'; then printf 'Write serial output with console_write, console_printf or console_line from firmware/main/console.h, so each line and audio frame is one write\n' >&2; exit 1; fi
	uv run python -m slate.board --check
	uv run python -m slate.web_config
	uv run ruff check server scripts tests hermes
	uv run ruff format --check server scripts tests hermes
	npm --prefix web run lint
	npm --prefix web run build
	uv run python -m unittest discover -s tests
	node --experimental-strip-types --test web/tests/*.test.mjs
	node scripts/check_perf_budget.mjs

web:
	npm --prefix web run dev

cloud-setup:
	$(CLOUD_KEYS) $(MODAL) SLATE_SEARCH=$(SEARCH) uv run python -m slate.cloud setup
	$(CLOUD_KEYS) $(MODAL) SLATE_SEARCH=$(SEARCH) uv run python -m slate.cloud deploy

cloud-deploy:
	$(CLOUD_KEYS) $(MODAL) uv run python -m slate.cloud deploy

warm:
	$(MODAL) uv run python -m slate.warm $(if $(filter 1,$(ON)),on,off) --hours $(or $(HOURS),12) $(if $(filter 0,$(PROBE)),--no-probe,)

warm-status:
	$(MODAL) uv run python -m slate.warm status

google-login:
	$(MODAL) uv run python -m slate.google_login

setup-link:
	$(MODAL) uv run python -m slate.cloud setup-link

home:
	@test -n "$(PLACE)" || (printf 'Pass PLACE="West Lafayette, Indiana"; it sets the operator Slate, or pass DEVICE=<id or name> for one linked Slate or DEVICE=all for every one\n' >&2; exit 1)
	$(MODAL) uv run python -m slate.cloud home --place "$(PLACE)" $(if $(DEVICE),--device "$(DEVICE)")

cloud-logs:
	$(MODAL) uv run modal app logs $(APP)

voice-deploy:
	$(MODAL) SLATE_DEMO=$(DEMO) uv run modal deploy -m slate.voice.stt
	$(MODAL) SLATE_DEMO=$(DEMO) uv run modal deploy -m slate.voice.tts

voice-check:
	$(MODAL) uv run python -m slate.voice check

dashboard:
	uv run python -m slate.cloud dashboard

demo:
	$(MODAL) uv run python -m slate.browser.view $(if $(PORT),--serial-port "$(PORT)")

browser-view:
	$(MODAL) uv run python -m slate.browser.view $(if $(PORT),--serial-port "$(PORT)")

agent-setup:
	uv run python -m slate.agent.runtime setup

agent-login:
	uv run python -m slate.agent.runtime login

agent:
	$(MODAL) uv run python -m slate.agent.runtime start

browser:
	$(MODAL) uv run python -m slate.browser.modal run

browser-stop:
	$(MODAL) uv run python -m slate.browser.modal stop

agent-check:
	$(MODAL) uv run python scripts/check_agent.py $(ARGS)

board:
	uv run python -m slate.board

firmware: board
	uv run python -m slate.pio -- $(PIO) run -d firmware -e $(FIRMWARE_ENV)

flash: firmware
	$(NEED_PORT)
ifneq ($(filter /dev/cu.usbmodem%,$(PORT)),)
	"$(PIO_PYTHON)" scripts/paced_flash.py -p "$(PORT)" -b 460800 write-flash 0x0 $(BUILD)/bootloader.bin 0x8000 $(BUILD)/partitions.bin 0x10000 $(BUILD)/firmware.bin
else
	$(PIO) run -d firmware -e $(FIRMWARE_ENV) -t upload --upload-port "$(PORT)"
endif

monitor:
	$(NEED_PORT)
	@$(if $(WRONG_CONSOLE),printf '%s talks on the %s USB port; %s shows only the boot ROM banner. Plug in that port or pass PORT=<port>\n' "$(FIRMWARE_ENV)" "$(if $(NATIVE_CONSOLE),native,UART)" "$(PORT)" >&2,true)
	$(PIO) device monitor -d firmware -e $(FIRMWARE_ENV) -p "$(PORT)" -b 921600

pins:
	uv run python scripts/pin_probe.py

hear:
	$(NEED_PORT)
	uv run python scripts/hear_speaker.py --port "$(PORT)"

pcb-check:
	uv run python scripts/check_pcb.py $(if $(filter command line environment,$(origin PORT)),--port "$(PORT)") $(foreach step,$(STEPS),--only $(step))

provision:
	$(NEED_PORT)
	$(NEED_WIFI)
	uv run python scripts/provision.py "$(PORT)" --ssid "$(SSID)" --password "$(PASSWORD)" $(ENTERPRISE_WIFI)

pair:
	$(NEED_WIFI)
	uv run python scripts/ble_setup.py --ssid "$(SSID)" --password "$(PASSWORD)" $(ENTERPRISE_WIFI)

bench: flash
ifeq ($(CALIBRATE),1)
	uv run python scripts/check_resources.py --port "$(PORT)" --calibrate
else
	uv run python scripts/check_bench.py "$(PORT)"
	uv run python scripts/check_resources.py --port "$(PORT)"
endif

sim-setup:
	bash scripts/qemu.sh

sim:
	uv run python -m slate.display $(if $(PANEL),--panel $(PANEL))

sim-check:
	@for check in $(SIM_CHECKS); do echo "uv run python scripts/check_$$check.py"; uv run python scripts/check_$$check.py || exit 1; done

sim-tft-check:
	uv run python scripts/check_tft.py $(ARGS)
	uv run python scripts/check_screenshot.py

screenshot:
	uv run python scripts/screenshot.py $(if $(filter command line environment,$(origin PORT)),--port "$(PORT)") $(ARGS)

sim-voice:
	$(MODAL) uv run python -m slate.voice firmware "$(INPUT)"

device-code-check:
	$(MODAL) uv run python scripts/check_device_code.py

profile:
	$(MODAL) PYTHONPATH=scripts uv run python -u -m scripts.profile_$(or $(WHAT),voice) $(ARGS)

eval:
	doppler run -- uv run python scripts/eval_agent.py $(or $(ARGS),longmemeval --limit 3 --grade)
