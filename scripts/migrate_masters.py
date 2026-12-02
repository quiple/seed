"""Migrate the LINE Seed JP sources and project exact static export inputs."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

import openstep_plist

from outline_compatibility import compatible_shapes, outline_signature

# Keep Regular first during glyph matching. Sort the editor's master list
# after matching so its display order does not affect outline correspondence.
WEIGHTS = {"Regular": 400, "Thin": 100, "Bold": 700, "ExtraBold": 800}
DIRECTIONS = ("kerningLTR", "kerningVertical")
MASTER_DATA = "com.line.seed.staticSource"
OUTLINE_DATA = "com.line.seed.originalOutline"
MASTER_ICON = "Master Icon Glyph Name"
VARIABLE_ORIGIN = "Variable Font Origin"
GENERATED_MARKER = ".line-seed-static-sources"
MASTER_FIELDS = {"fontMaster", "instances", *DIRECTIONS}
RECORD_KEYS = {
    "customParameters": "name",
    "featurePrefixes": "name",
    "features": "tag",
    "properties": "key",
}


def read(path, *, numbers=True):
    return openstep_plist.loads(path.read_text(encoding="utf-8"), use_numbers=numbers)


def write(path, data):
    text = openstep_plist.dumps(
        data, indent=0, sort_keys=False, single_line_tuples=True,
        float_precision=12, unicode_escape=False, escape_newlines=False,
    )
    path.write_text(text + "\n", encoding="utf-8")


def write_glyph(path, data):
    # Glyphs normally writes each node tuple on one line.
    def compact(layer):
        result = {**layer}
        if "shapes" in layer:
            result["shapes"] = [
                {**shape, "nodes": [tuple(node) for node in shape["nodes"]]}
                for shape in layer["shapes"]
            ]
        if "background" in layer:
            result["background"] = compact(layer["background"])
        return result

    write(path, {**data, "layers": [compact(layer) for layer in data["layers"]]})


def changes(shared, original):
    return {
        "set": {key: value for key, value in original.items() if value != shared.get(key)},
        "remove": [key for key in shared if key not in original],
    }


def apply_changes(shared, patch):
    return {
        **{key: value for key, value in shared.items() if key not in patch["remove"]},
        **patch["set"],
    }


def font_changes(shared, original):
    # Store only weight-specific feature and metadata records. A change to a
    # shared feature still propagates to every static weight using that record.
    patch = changes(
        {key: value for key, value in shared.items() if key not in RECORD_KEYS},
        {key: value for key, value in original.items() if key not in RECORD_KEYS},
    )
    patch["records"] = {}
    for field, key in RECORD_KEYS.items():
        ref = {record[key]: record for record in shared.get(field, [])}
        source = {record[key]: record for record in original.get(field, [])}
        if len(ref) != len(shared.get(field, [])) or len(source) != len(original.get(field, [])):
            raise ValueError(f"duplicate records in {field}")
        delta = changes(ref, source)
        if delta["set"] or delta["remove"] or list(ref) != list(source):
            if list(ref) != list(source):
                delta["order"] = list(source)
            patch["records"][field] = delta
    return patch


def restore_font_info(shared, patch):
    result = apply_changes(shared, patch)
    for field, delta in patch["records"].items():
        key = RECORD_KEYS[field]
        ref = {record[key]: record for record in result.get(field, [])}
        entries = apply_changes(ref, delta)
        if "order" in delta:
            order = [name for name in delta["order"] if name in entries]
            entries = {name: entries[name] for name in dict.fromkeys([*order, *entries])}
        result[field] = list(entries.values())
    return result


def fingerprint(shapes):
    # Normalize numeric type for a stable fingerprint across Glyphs saves.
    def number(value):
        return int(value) if value == int(value) else value

    canonical = [
        (int(shape["closed"]), [(number(x), number(y), kind) for x, y, kind in shape["nodes"]])
        for shape in shapes
    ]
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()


def source_packages(path):
    return {weight: path / f"LINESeedJP-{weight}.glyphspackage" for weight in WEIGHTS}


def glyph_fields(glyph):
    return {key: value for key, value in glyph.items() if key != "layers"}


def package_files(package):
    return sorted(path.name for path in (package / "glyphs").glob("*.glyph"))


def prepare_font(infos):
    shared = {key: value for key, value in infos["Regular"].items() if key not in MASTER_FIELDS}
    font = {
        **shared,
        "axes": [{"name": "Weight", "tag": "wght"}],
        "fontMaster": [],
        "instances": [],
        **{name: {} for name in DIRECTIONS},
    }

    for weight, coordinate in WEIGHTS.items():
        info = infos[weight]
        original_master, = info["fontMaster"]
        original_instance, = info["instances"]
        source_id = original_master["id"]
        if original_instance["name"] != weight or original_instance.get("instanceInterpolations") != {source_id: 1}:
            raise ValueError(f"{weight} must have one instance at its original master")
        if set(info) - set(shared) - MASTER_FIELDS or "axes" in info:
            raise ValueError(f"{weight} has unsupported font-level fields")

        master_id = str(uuid5(NAMESPACE_URL, "https://github.com/line/seed/" + weight)).upper()
        metadata = {
            "originalId": source_id,
            "originalName": original_master["name"],
            "font": font_changes(shared, {key: value for key, value in info.items() if key not in MASTER_FIELDS}),
            "glyphs": {},
        }
        master = {
            **original_master,
            "id": master_id,
            "name": weight,
            "axesValues": [coordinate],
            "userData": {**original_master.get("userData", {}), MASTER_DATA: metadata},
        }
        if "stems" in shared and "stemValues" not in master:
            master["stemValues"] = [0] * len(shared["stems"])
            metadata["omitStemValues"] = 1
        for name in DIRECTIONS:
            font[name][master_id] = info[name][source_id]
        font["fontMaster"].append(master)
        font["instances"].append({
            **original_instance,
            "axesValues": [coordinate],
            "instanceInterpolations": {master_id: 1},
        })
    return font


def without_parameter(parameters, name):
    return [parameter for parameter in parameters if parameter["name"] != name]


def configure_master_display(font):
    masters = font["fontMaster"]
    masters.sort(key=lambda master: master["axesValues"])
    for master in masters:
        master["customParameters"] = [
            *without_parameter(master["customParameters"], MASTER_ICON),
            {"name": MASTER_ICON, "value": master["name"][0]},
        ]
    regular = next(master for master in masters if master["name"] == "Regular")
    font["customParameters"] = [
        *without_parameter(font["customParameters"], VARIABLE_ORIGIN),
        {"name": VARIABLE_ORIGIN, "value": regular["id"]},
    ]


def merge_glyph(glyphs, masters):
    shared = glyph_fields(glyphs[0])
    if any(glyph["glyphname"] != shared["glyphname"] for glyph in glyphs):
        raise ValueError("glyph names differ")
    layers = []
    for master, glyph in zip(masters, glyphs):
        layer, = glyph["layers"]
        metadata = master["userData"][MASTER_DATA]
        if layer["layerId"] != metadata["originalId"]:
            raise ValueError("layer does not reference the original master")
        delta = changes(shared, glyph_fields(glyph))
        if delta["set"] or delta["remove"]:
            metadata["glyphs"][glyph["glyphname"]] = delta
        layers.append({**layer, "layerId": master["id"]})

    original = [layer.get("shapes", []) for layer in layers]
    weight_order = sorted(range(len(masters)), key=lambda index: masters[index]["axesValues"])
    transformed = compatible_shapes(original, weight_order)
    if len(set(map(outline_signature, transformed))) != 1:
        raise ValueError("node types or contours still differ between masters")
    for layer, before, after in zip(layers, original, transformed):
        if before == after:
            continue
        if "background" in layer or OUTLINE_DATA in layer.get("userData", {}):
            raise ValueError("layer already has a background or an archived outline")
        layer["shapes"] = after
        layer["background"] = {"shapes": before}
        layer["userData"] = {
            **layer.get("userData", {}),
            OUTLINE_DATA: {"foreground": fingerprint(after), "background": fingerprint(before)},
        }
    return {**shared, "layers": layers}


def extract_font(font, master, instance):
    metadata = master["userData"][MASTER_DATA]
    source_id = metadata["originalId"]
    shared = {key: value for key, value in font.items() if key not in {*MASTER_FIELDS, "axes"}}
    shared["customParameters"] = without_parameter(shared["customParameters"], VARIABLE_ORIGIN)
    info = restore_font_info(shared, metadata["font"])
    original_master = {key: value for key, value in master.items() if key not in {"axesValues", "userData"}}
    original_master["customParameters"] = without_parameter(master["customParameters"], MASTER_ICON)
    original_master["id"] = source_id
    original_master["name"] = metadata["originalName"]
    if metadata.get("omitStemValues") and not any(original_master.get("stemValues", [])):
        original_master.pop("stemValues", None)
    user_data = {key: value for key, value in master["userData"].items() if key != MASTER_DATA}
    if user_data:
        original_master["userData"] = user_data
    original_instance = {key: value for key, value in instance.items() if key != "axesValues"}
    original_instance["instanceInterpolations"] = {source_id: 1}
    info["fontMaster"] = [original_master]
    info["instances"] = [original_instance]
    for name in DIRECTIONS:
        info[name] = {source_id: font[name][master["id"]]}
    return info


def extract_glyph(glyph, master):
    layer = next(layer for layer in glyph["layers"] if layer["layerId"] == master["id"])
    metadata = master["userData"][MASTER_DATA]
    source = {**layer, "layerId": metadata["originalId"]}
    user_data = dict(layer.get("userData", {}))
    archive = user_data.pop(OUTLINE_DATA, None)
    if archive:
        background = source.pop("background", {}).get("shapes", [])
        live_outline = source.get("shapes", [])
        if archive == {"foreground": fingerprint(live_outline), "background": fingerprint(background)}:
            if background:
                source["shapes"] = background
            else:
                source.pop("shapes", None)
    if user_data:
        source["userData"] = user_data
    else:
        source.pop("userData", None)

    shared = glyph_fields(glyph)
    delta = metadata["glyphs"].get(glyph["glyphname"])
    return {**(apply_changes(shared, delta) if delta else shared), "layers": [source]}


def font_instances(font):
    by_name = {instance["name"]: instance for instance in font["instances"]}
    for master in font["fontMaster"]:
        yield master, by_name[master["name"]]


def migrate(sources, output):
    originals = source_packages(sources)
    infos = {weight: read(package / "fontinfo.plist") for weight, package in originals.items()}
    order = read(originals["Regular"] / "order.plist", numbers=False)
    files = package_files(originals["Regular"])
    if not files or any(order != read(package / "order.plist", numbers=False)
                        or files != package_files(package) for package in originals.values()):
        raise ValueError("original packages must have the same set and order of glyphs")
    if output.exists():
        raise FileExistsError(f"output package already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    stats = {"glyphs": 0, "changed": 0, "different_path_counts": 0}
    font = prepare_font(infos)
    with TemporaryDirectory(dir=output.parent) as tmp:
        package = Path(tmp) / output.name
        (package / "glyphs").mkdir(parents=True)
        for index, filename in enumerate(files, 1):
            glyphs = [read(path / "glyphs" / filename) for path in originals.values()]
            try:
                merged = merge_glyph(glyphs, font["fontMaster"])
            except ValueError as error:
                raise ValueError(f"{filename}: {error}") from error
            stats["glyphs"] += 1
            stats["changed"] += any(OUTLINE_DATA in layer.get("userData", {}) for layer in merged["layers"])
            stats["different_path_counts"] += len({
                len(glyph["layers"][0].get("shapes", [])) for glyph in glyphs
            }) > 1
            destination = package / "glyphs" / filename
            write_glyph(destination, merged)
            loaded = read(destination)
            if merged != loaded:
                raise ValueError(f"{filename}: serialization changed the outline or glyph data")
            for master, original in zip(font["fontMaster"], glyphs):
                if extract_glyph(loaded, master) != original:
                    raise ValueError(f"{filename} ({master['name']}): static glyph round trip failed")
            if index % 1000 == 0:
                print(f"Processed {index:,}/{len(files):,} glyphs", flush=True)

        configure_master_display(font)
        write(package / "fontinfo.plist", font)
        shutil.copyfile(originals["Regular"] / "order.plist", package / "order.plist")
        loaded = read(package / "fontinfo.plist")
        for master, instance in font_instances(loaded):
            if extract_font(loaded, master, instance) != infos[instance["name"]]:
                raise ValueError(f"{instance['name']}: static font metadata round trip failed")
        package.rename(output)
    print(json.dumps(stats), flush=True)


def extract_static(source, output):
    font = read(source / "fontinfo.plist")
    files = package_files(source)
    if not files:
        raise ValueError("input project has no glyph files")
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"output must be a directory: {output}")
    if output.is_dir() and any(output.iterdir()) and not (output / GENERATED_MARKER).is_file():
        raise FileExistsError(f"refusing to replace a non-generated directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Use a fresh directory so a glyph removed since the last build cannot
    # survive in the generated packages.
    with TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "sources"
        packages = source_packages(stage)
        masters = {}
        for master, instance in font_instances(font):
            name = instance["name"]
            package = packages[name]
            (package / "glyphs").mkdir(parents=True)
            write(package / "fontinfo.plist", extract_font(font, master, instance))
            shutil.copyfile(source / "order.plist", package / "order.plist")
            masters[name] = master
        for filename in files:
            glyph = read(source / "glyphs" / filename)
            for name, master in masters.items():
                write_glyph(packages[name] / "glyphs" / filename, extract_glyph(glyph, master))
        (stage / GENERATED_MARKER).touch()
        backup = Path(tmp) / "previous"
        if output.exists():
            output.rename(backup)
        try:
            stage.rename(output)
        except OSError:
            if backup.exists():
                backup.rename(output)
            raise
    for package in source_packages(output).values():
        print(package)


def verify(source):
    font = read(source / "fontinfo.plist")
    master_ids = {master["id"] for master in font["fontMaster"]}
    files = package_files(source)
    if len(master_ids) != len(WEIGHTS) or not files:
        raise ValueError("project must contain four masters and at least one glyph")
    for filename in files:
        glyph = read(source / "glyphs" / filename)
        layers = glyph["layers"]
        if {layer["layerId"] for layer in layers} != master_ids or len(layers) != len(master_ids):
            raise ValueError(f"{filename}: master layers differ from the project")
        if len({outline_signature(layer.get("shapes", [])) for layer in layers}) != 1:
            raise ValueError(f"{filename}: incompatible contour or node types")
    print(f"{len(files):,} glyphs have matching contour and node types in all {len(master_ids)} masters")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    jobs = {"migrate": migrate, "extract-static": extract_static, "verify": verify}
    for name, action in jobs.items():
        command = commands.add_parser(name)
        command.add_argument("source", type=Path)
        if name != "verify":
            command.add_argument("output", type=Path)
        command.set_defaults(action=action)
    args = parser.parse_args()
    if args.command == "verify":
        args.action(args.source)
    else:
        args.action(args.source, args.output)


if __name__ == "__main__":
    main()
