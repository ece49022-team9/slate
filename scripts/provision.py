import argparse
import asyncio
import getpass
from pathlib import Path

from slate.board import ROOT
from slate.link import Link, open_board
from slate.voice.device import cloud, socket_url
from slate.wifi import SERIAL_LINE_MAX, ca_commands, wifi_command

CA_SECONDS = 5
JOIN_SECONDS = 30
EAP_JOIN_SECONDS = 45
CLOUD_SECONDS = 30
FAILURES = ("slate.net: provisioning", "slate.net: invalid", "slate.net: could not")


async def send(
    link: Link, line: str, seconds: float, success: str, *failures: str
) -> str:
    waiters = {
        asyncio.ensure_future(link.wait_for(text, seconds)): text
        for text in (success, *failures, *FAILURES)
    }
    try:
        link.type(f"!{line}\n")
        done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finished = done.pop()
        try:
            reply = finished.result()
        except TimeoutError:
            raise RuntimeError(
                f"slate.provision: the board did not say {success!r} within {seconds} s"
            ) from None
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
    if waiters[finished] != success:
        raise RuntimeError(f"slate.provision: {reply.strip()}")
    return reply


async def provision(port: str, command: str, ca: list[str], enterprise: bool) -> None:
    url, token = cloud()
    link, reader = await open_board(port, ROOT / ".local/bench-serial.log")
    try:
        for line in ca:
            await send(link, line, CA_SECONDS, "slate.net: ca ")
        saved = await send(
            link,
            command,
            EAP_JOIN_SECONDS if enterprise else JOIN_SECONDS,
            "slate.net: saved",
        )
        joined = [line for line in link.lines if line.startswith("slate.net: up")]
        print(f"slate.provision: {(joined[-1] if joined else saved).strip()}")
        await send(
            link,
            f"cloud {socket_url(url)} {token}",
            CLOUD_SECONDS,
            "slate.cloud: connected",
            "slate.cloud: invalid provisioning",
        )
        print(f"slate.provision: board connected to {url}")
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def arguments(
    argv: list[str] | None = None,
) -> tuple[argparse.Namespace, str, list[str]]:
    parser = argparse.ArgumentParser()
    parser.add_argument("port")
    parser.add_argument("--ssid", required=True)
    parser.add_argument("--password", default="")
    parser.add_argument("--identity")
    parser.add_argument("--anonymous-identity")
    parser.add_argument("--ca-cert", type=Path)
    parser.add_argument("--server-domain")
    args = parser.parse_args(argv)
    if not args.identity:
        args.identity = None
        for flag in ("anonymous_identity", "ca_cert", "server_domain"):
            if getattr(args, flag):
                parser.error(f"--{flag.replace('_', '-')} needs --identity")
    if args.server_domain and not args.ca_cert:
        parser.error("--server-domain needs --ca-cert")
    if args.identity and not args.password:
        args.password = getpass.getpass(
            f"Password for {args.identity} on {args.ssid}: "
        )
    try:
        command = wifi_command(
            args.ssid,
            args.password,
            args.identity,
            args.anonymous_identity,
            args.server_domain,
        )
        ca = ca_commands(args.ca_cert.read_bytes()) if args.ca_cert else []
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if len(command) > SERIAL_LINE_MAX:
        parser.error("the Wi-Fi settings are too long for one serial command")
    return args, command, ca


def main() -> None:
    args, command, ca = arguments()
    if args.identity and not ca:
        print(
            f"slate.provision: warning: the board will join {args.ssid} without "
            "checking the server certificate; pass --ca-cert to check it"
        )
    asyncio.run(provision(args.port, command, ca, args.identity is not None))


if __name__ == "__main__":
    main()
