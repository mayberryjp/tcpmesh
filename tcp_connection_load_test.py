"""Create and hold many TCP connections to explicitly authorized targets."""

import argparse
import asyncio
import logging
import random
from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    host: str
    port: int


def parse_target(value: str) -> Target:
    host, separator, port_text = value.rpartition(":")
    if not separator or not host or not port_text.isdecimal():
        raise argparse.ArgumentTypeError("targets must use HOST:PORT format")

    port = int(port_text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("target port must be between 1 and 65535")

    return Target(host, port)


async def open_connection(
    target: Target,
    semaphore: asyncio.Semaphore,
    timeout: float,
) -> None:
    async with semaphore:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(target.host, target.port), timeout=timeout
            )
        except (asyncio.TimeoutError, OSError) as error:
            logging.warning("FAILURE %s:%s: %s", target.host, target.port, error)
            return

    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    logging.info("SUCCESS %s:%s", target.host, target.port)


async def connection_worker(
    randomizer: random.Random,
    targets: list[Target],
    semaphore: asyncio.Semaphore,
    timeout: float,
    retry_delay: float,
) -> None:
    while True:
        await open_connection(randomizer.choice(targets), semaphore, timeout)
        if retry_delay:
            await asyncio.sleep(retry_delay)


async def run_load_test(args: argparse.Namespace) -> int:
    randomizer = random.Random(args.seed)
    semaphore = asyncio.Semaphore(args.concurrency)
    logging.info(
        "Starting %s continuous workers across %s authorized targets.",
        args.connections,
        len(args.target),
    )
    tasks = [
        connection_worker(
            randomizer,
            args.target,
            semaphore,
            args.connect_timeout,
            args.retry_delay,
        )
        for _ in range(args.connections)
    ]
    await asyncio.gather(*tasks)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Open TCP connections only to targets you are authorized to test."
    )
    parser.add_argument(
        "--target",
        type=parse_target,
        action="append",
        required=True,
        help="Authorized target in HOST:PORT format. Repeat to distribute connections.",
    )
    parser.add_argument(
        "--connections",
        type=int,
        default=10_000,
        help="Number of continuous connection workers.",
    )
    parser.add_argument("--concurrency", type=int, default=1_000)
    parser.add_argument("--connect-timeout", type=float, default=5.0)
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=0.0,
        help="Seconds each worker waits before opening its next connection.",
    )
    parser.add_argument("--seed", type=int, help="Optional seed for repeatable target selection.")
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.connections < 1:
        parser.error("--connections must be at least 1")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.connect_timeout <= 0:
        parser.error("--connect-timeout must be positive")
    if args.retry_delay < 0:
        parser.error("--retry-delay cannot be negative")


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    validate_args(parser, args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    return asyncio.run(run_load_test(args))


if __name__ == "__main__":
    raise SystemExit(main())
