#!/usr/bin/env python3
"""Pack extension/ (FIM Local) into a .vsix with the standard library only (no npm, no network).

    python3 scripts/build-vsix.py            # -> out/fim-local-<version>.vsix

Install it with "Extensions: Install from VSIX..." in VS Code. `npx @vscode/vsce package`
in extension/ makes an equivalent file if you prefer the official tool.
"""

from __future__ import annotations

import json
import os
import sys
import zipfile
from xml.sax.saxutils import escape, quoteattr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(ROOT, "extension")

# file (from the project folder) -> name inside the package's extension/ folder
FILES = {
    "extension/package.json": "package.json",
    "extension/extension.js": "extension.js",
    "extension/recorder.js": "recorder.js",
    "extension/server.js": "server.js",
    "extension/completion.js": "completion.js",
    "extension/README.md": "readme.md",
    "LICENSE": "LICENSE.txt",
    "NOTICE": "NOTICE.txt",
}

CONTENT_TYPES = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\
<Default Extension=".json" ContentType="application/json"/>\
<Default Extension=".js" ContentType="application/javascript"/>\
<Default Extension=".md" ContentType="text/markdown"/>\
<Default Extension=".txt" ContentType="text/plain"/>\
<Default Extension=".vsixmanifest" ContentType="text/xml"/>\
</Types>
"""


def manifest(pkg: dict) -> str:
    a = quoteattr
    props = {
        "Microsoft.VisualStudio.Code.Engine": pkg["engines"]["vscode"],
        "Microsoft.VisualStudio.Code.ExtensionDependencies": "",
        "Microsoft.VisualStudio.Code.ExtensionPack": "",
        "Microsoft.VisualStudio.Code.ExtensionKind": "workspace",
        "Microsoft.VisualStudio.Code.LocalizedLanguages": "",
        "Microsoft.VisualStudio.Services.GitHubFlavoredMarkdown": "true",
        "Microsoft.VisualStudio.Services.Content.Pricing": "Free",
    }
    prop_xml = "\n".join(f"      <Property Id={a(k)} Value={a(v)} />" for k, v in props.items())
    return f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" \
xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id={a(pkg["name"])} Version={a(pkg["version"])} Publisher={a(pkg["publisher"])} />
    <DisplayName>{escape(pkg["displayName"])}</DisplayName>
    <Description xml:space="preserve">{escape(pkg["description"])}</Description>
    <Tags></Tags>
    <Categories>{escape(",".join(pkg.get("categories", [])))}</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
{prop_xml}
    </Properties>
    <License>extension/LICENSE.txt</License>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>
  </Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true" />
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/readme.md" Addressable="true" />
    <Asset Type="Microsoft.VisualStudio.Services.Content.License" Path="extension/LICENSE.txt" Addressable="true" />
  </Assets>
</PackageManifest>
"""


def build(out_dir: str) -> str:
    with open(os.path.join(EXT, "package.json"), encoding="utf-8") as fh:
        pkg = json.load(fh)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"{pkg['name']}-{pkg['version']}.vsix")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("extension.vsixmanifest", manifest(pkg))
        for src, dst in FILES.items():
            z.write(os.path.join(ROOT, src), "extension/" + dst)
    return out


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "out")))
