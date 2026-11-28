"""The five Accessibility functions used by the Edge fixture, from macOS itself."""

import objc
from Foundation import NSBundle

_bundle = NSBundle.bundleWithPath_(
    "/System/Library/Frameworks/ApplicationServices.framework"
)
_element = b"^{__AXUIElement=}"
_owned = {"retval": {"already_cfretained": True}}
_out = {"arguments": {2: {"already_cfretained": True}}}
objc.loadBundleFunctions(
    _bundle, globals(), [("AXUIElementGetTypeID", b"Q", "")], skip_undefined=False
)
objc.registerCFSignature(
    "AXUIElementRef", _element, globals()["AXUIElementGetTypeID"]()
)
objc.loadBundleFunctions(
    _bundle,
    globals(),
    [
        ("AXUIElementCreateApplication", _element + b"i", "", _owned),
        ("AXUIElementCopyAttributeValue", b"i" + _element + b"@o^@", "", _out),
        (
            "AXUIElementCopyActionNames",
            b"i" + _element + b"o^@",
            "",
            {"arguments": {1: {"already_cfretained": True}}},
        ),
        ("AXUIElementPerformAction", b"i" + _element + b"@", ""),
    ],
    skip_undefined=False,
)
