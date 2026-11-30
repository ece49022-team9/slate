from slate.screen import assets


def main() -> None:
    assets.write()
    sizes = assets.flash_bytes()
    for name, size in sizes.items():
        print(f"slate.tft.assets: {name} {size} B")
    print(f"slate.tft.assets: total {sum(sizes.values())} B in {assets.SOURCE}")


if __name__ == "__main__":
    main()
