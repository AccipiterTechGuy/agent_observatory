import sys

from heads.platform import native_entry

if __name__ == "__main__":
    # Changed 2026-11-11: macOS runs the native client (heads/platform/darwin);
    # Linux keeps the GTK app exactly as before.
    native = native_entry()
    if native is not None:
        sys.exit(native(sys.argv[1:]))
    from heads.app import main
    sys.exit(main())
