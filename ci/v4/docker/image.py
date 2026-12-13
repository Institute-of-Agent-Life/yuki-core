"""Make the image the Mac's linux-aarch64 platform runs in, from its recipe, and leave nothing else in Docker.

python3 ci/v4/docker/image.py [--record FILE]

The image is yuki-v41/linux-arm64:<the first 12 hex of the recipe's SHA-256>. The build sends the recipe
alone, with no context. Afterwards the build cache records that appeared during the build and that its own
steps made, its RUN step's result, are pruned by their IDs. Every other record that appeared meanwhile stays
and is listed as left: the pull of the base image, which another project pulling the same digest may share
and the image's own layers share while it stays, another project's build, and the "local source" every build
makes. A build that fails prunes nothing: its own step may never have run, and a record described as that step
can be another checkout's, which changed only the FROM line. The records that appeared are listed as left.
The tag is read once, by docker image inspect, which gives the image's ID; from then on the image goes by that
ID, which no later build or docker tag moves. Once docker image inspect shows it is for the platform without
volumes, and only then, it runs to answer for its toolchain; if it does, its ID is recorded as accepted where
roots.json says (linux-aarch64's docker accepted), the only image ci/windows.py --linux-arm64 runs, and an
older yuki-v41/linux-arm64 image is removed by its ID. The record names the image's ID, size and recipe
digest, and Docker's disk before and after: Docker.raw's allocated bytes, as du counts them, and docker
system df.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "ci"), str(ROOT / "ci/v4")]
import budget  # noqa: E402
from source import digest  # noqa: E402
from windows import docker, docker_disk, image_problems, image_tag  # noqa: E402

# What the image must answer before it replaces an older one.
ANSWERS = {"python3 --version": "Python 3.12.", "rustc --version": "rustc 1.96.0 ", "cargo --version": "cargo 1.96.0 ",
           "cargo clippy --version": "clippy ", "rustfmt --version": "rustfmt ", "git --version": "git version ",
           "cc --version": "cc ", "c++ --version": "c++ ", "curl --version": "curl ", "lsof -v": "lsof",
           "ps --version": "ps from procps", "ssh -V": "OpenSSH_", "id -u": "1000"}


def cache():
    """The builder's cache records: each one's description, by its ID."""
    records = [json.loads(line) for line in docker("buildx", "du", "--format", "{{json .}}").splitlines()
               if line.strip()]
    return {record["ID"]: record.get("Description") or "" for record in records}


def owned(recipe):
    """Whether a cache record, by its description, is the result of one of the recipe's own steps, as BuildKit
    describes it: its RUN step's command, each line continuation taken out. The recipe copies nothing, since
    the build has no context. The pull of the image its FROM pins is not its own: another project pulling the
    same digest makes a record BuildKit describes alike."""
    steps = {"mount / from exec /bin/sh -c " + line[len("RUN "):]
             for line in re.sub(r"\\\n", "", recipe.decode("utf-8")).splitlines() if line.startswith("RUN ")}
    return lambda description: description in steps


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    settings = budget.load_roots()["hosts"]["mac"]["platforms"]["linux-aarch64"]["docker"]
    recipe = (ROOT / settings["recipe"]).read_bytes()
    tag = image_tag(recipe)
    record = {"image": tag, "recipe": settings["recipe"], "recipe_sha256": digest(recipe), "before": docker_disk(settings)}
    accepted = budget.expand(settings["accepted"])
    try:  # a fresh workspace has no folder for it yet; one reached through a link is refused before anything
        budget.make_real_dir(accepted.parent)
    except OSError as error:
        raise SystemExit(f"the acceptance record cannot be kept: {error}") from None
    accepted.unlink(missing_ok=True)  # an image is accepted again, or not at all
    held = cache()
    if docker("image", "ls", "--quiet", tag).strip():
        record["built"] = False
    else:
        built = subprocess.run(["docker", "build", "--platform", settings["platform"], "--provenance=false",
                                "--sbom=false", "--tag", tag, "-"], input=recipe)
        record["built"] = built.returncode == 0
        appeared = {key: text for key, text in cache().items() if key not in held}
        if built.returncode:
            record["build_cache"] = {"made": [], "kept": [], "left": dict(sorted(appeared.items()))}
            raise SystemExit(f"the build failed: {json.dumps(record)}")
        ours = owned(recipe)
        made = sorted(key for key, text in appeared.items() if ours(text))  # what no other build makes
        for entry in made:
            docker("buildx", "prune", "--force", "--filter", "id=" + entry)
        record["build_cache"] = {"made": made, "kept": sorted(set(cache()) & set(made)),
                                 "left": {key: text for key, text in sorted(appeared.items()) if key not in made}}
    info = json.loads(docker("image", "inspect", tag))[0]
    record["id"] = info["Id"]
    problems = image_problems(info, settings["platform"])
    if problems:
        raise SystemExit(f"{tag} ({record['id']}) cannot run a card: {'; '.join(problems)}")
    name = "yuki-v41-image-" + uuid.uuid4().hex
    script = "; ".join(f"echo '== {command}'; {command} 2>&1 | head -1" for command in ANSWERS)
    said = docker("run", "--rm", "--pull=never", "--read-only", "--log-driver=none", "--network=none",
                  "--platform", settings["platform"], "--name", name, record["id"], "sh", "-c", script)
    answers = dict(zip(ANSWERS, [part.split("\n", 1)[1].strip() for part in said.split("== ")[1:]]))
    record["answers"] = answers
    wrong = [command for command, start in ANSWERS.items() if not answers.get(command, "").startswith(start)]
    if wrong:
        raise SystemExit(f"{tag} ({record['id']}) does not answer {', '.join(wrong)}: {json.dumps(answers)}")
    budget.write_json(accepted, {"image": tag, "id": record["id"], "recipe_sha256": record["recipe_sha256"]})
    record["size"] = json.loads(docker("image", "ls", "--format", "{{json .}}", tag).splitlines()[0])
    older = [line.split() for line in docker("image", "ls", "--format", "{{.ID}} {{.Repository}}:{{.Tag}}",
                                             "yuki-v41/linux-arm64").splitlines() if line.strip()]
    record["removed_images"] = [{"id": image, "tag": named} for image, named in older if named != tag]
    for entry in record["removed_images"]:
        docker("image", "rm", entry["id"])
    record["after"] = docker_disk(settings)
    text = json.dumps(record, indent=1)
    if args.record:
        args.record.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
