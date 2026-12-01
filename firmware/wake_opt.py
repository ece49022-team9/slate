Import("env")

TARGETS = ("esp-micro-speech-features", "wake.cpp", "wake_logic.cpp")


def speed_up(env, node):
    path = str(node)
    if not any(part in path for part in TARGETS):
        return node
    flags = [f for f in env.get("CCFLAGS", []) if f != "-Os"]
    flags.append("-O3")
    return env.Object(node, CCFLAGS=flags)


env.AddBuildMiddleware(speed_up)
