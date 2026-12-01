cd /Users/sudarshan/.blob/worktrees/slate-0b5fa3b7
export PATH=$HOME/.local/bin:$PATH PLATFORMIO_CORE_DIR=$HOME/.platformio-g2
until grep -q "^exit" /tmp/g2/simcloud.log 2>/dev/null; do sleep 5; done
make firmware FIRMWARE_ENV=slate-s3-voice-test-tft > /tmp/g2/build-s3.log 2>&1; echo "s3-tft $?" > /tmp/g2/build-more.status
make firmware FIRMWARE_ENV=slate-s3-voice-test > /tmp/g2/build-oled.log 2>&1; echo "s3-oled $?" >> /tmp/g2/build-more.status
