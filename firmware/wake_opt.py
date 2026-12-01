Import("env")

TARGETS = ("esp-micro-speech-features", "wake.cpp", "wake_logic.cpp")


def speed_up(env, node):
    path = str(node)
    if not any(part in path for part in TARGETS):
        return node
    flags = [f for f in env.get("CCFLAGS", []) if f != "-Os"]
    flags.append("-O3")
    if "esp-micro-speech-features" in path:
        defs = [
            d
            for d in env.get("CPPDEFINES", [])
            if d != "USE_ESP32"
            and (not isinstance(d, (list, tuple)) or d[0] != "USE_ESP32")
        ]
        return env.Object(node, CCFLAGS=flags + ["-UUSE_ESP32"], CPPDEFINES=defs)
    return env.Object(node, CCFLAGS=flags)


env.AddBuildMiddleware(speed_up)
