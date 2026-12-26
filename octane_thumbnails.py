"""Render thumbnails from saved scenes in 3ds Max Batch."""

import json
import os
from pathlib import Path
import tempfile
import time


def start_batch(executable, scene, jobs, finished):
    from PySide6.QtCore import QProcess, QProcessEnvironment, QTimer

    if not executable.is_file():
        raise FileNotFoundError(f"3ds Max Batch was not found: {executable}")
    workspace = tempfile.TemporaryDirectory(prefix="mab-octane-", ignore_cleanup_errors=True)
    directory = Path(workspace.name)
    request = directory / "request.json"
    result = directory / "result.json"
    request.write_text(json.dumps({"scene": str(scene), "jobs": jobs}), encoding="utf-8")
    bootstrap = directory / "run.py"
    bootstrap.write_text(
        f"import runpy\nrunpy.run_path({str(Path(__file__).resolve())!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    environment = QProcessEnvironment.systemEnvironment()
    environment.insert("MAB_OCTANE_BATCH", str(request))
    process = QProcess()
    process.setWorkingDirectory(str(executable.parent))
    process.setProcessEnvironment(environment)
    process.setStandardOutputFile(QProcess.nullDevice())
    process.setStandardErrorFile(QProcess.nullDevice())
    process.start(str(executable), [
        str(bootstrap), "-safescene", "on", "-dm", "on",
        "-listenerlog", str(directory / "listener.log"), "-log", str(directory / "max.log"),
    ])

    last_activity = time.monotonic()
    last_update = None

    def poll():
        nonlocal last_activity, last_update
        report = {"completed": [], "failed": []}
        try:
            if result.is_file():
                report = json.loads(result.read_text(encoding="utf-8"))
            current_update = result.stat().st_mtime_ns if result.is_file() else None
            if current_update != last_update:
                last_activity = time.monotonic()
                last_update = current_update
            if process.state() != QProcess.ProcessState.NotRunning:
                if time.monotonic() - last_activity < 900:
                    QTimer.singleShot(250, poll)
                    return
                process.kill()
                report["error"] = "3ds Max Batch stopped reporting thumbnail progress."
            elif not report.get("done"):
                if process.error() == QProcess.ProcessError.FailedToStart:
                    report["error"] = process.errorString()
                else:
                    report.setdefault("error", f"3ds Max Batch exited before finishing (code {process.exitCode()}).")
        except (OSError, ValueError) as error:
            report["error"] = str(error)
        workspace.cleanup()
        finished(report)

    QTimer.singleShot(250, poll)


def _save_thumbnail(image, destination):
    from PySide6.QtGui import QImage

    if image.isNull():
        raise RuntimeError("The renderer did not produce a readable frame.")
    samples = (image.pixelColor(x, y) for x in range(0, image.width(), 16)
               for y in range(0, image.height(), 16))
    if not any(pixel.alpha() and pixel.value() for pixel in samples):
        raise RuntimeError("The renderer produced a blank frame.")

    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".jpg", delete=False) as file:
        pending = Path(file.name)
    try:
        if not image.convertToFormat(QImage.Format.Format_RGB888).save(str(pending), "JPEG", 96):
            raise RuntimeError("Could not encode the thumbnail as JPEG.")
        pending.replace(destination)
    finally:
        pending.unlink(missing_ok=True)


def _run_worker(request):
    from pymxs import runtime as rt
    from PySide6.QtGui import QImage

    data = json.loads(request.read_text(encoding="utf-8"))
    result = request.with_name("result.json")
    frame = request.with_name("frame.png")
    report = {"completed": [], "failed": [], "done": False}

    def publish():
        pending = result.with_suffix(".tmp")
        pending.write_text(json.dumps(report), encoding="utf-8")
        pending.replace(result)

    try:
        scene = Path(data["scene"])
        engine = scene.stem.lower()
        os.chdir(scene.parent)
        if not rt.loadMaxFile(scene.as_posix(), quiet=True):
            raise RuntimeError(f"Could not open {scene}.")
        renderer = ''.join(c for c in str(rt.renderers.current).lower() if c.isalnum())
        if engine not in renderer:
            raise RuntimeError(f"The saved scene did not load with {scene.stem} as the Production renderer.")
        camera = rt.viewport.getCamera()
        if not camera:
            raise RuntimeError(f"{scene.name} has no active camera.")
        objects = [rt.getNodeByName(name) for name in ("Sphere001", "Cylinder001")]
        if not all(objects):
            raise RuntimeError(f"{scene.name} is missing Sphere001 or Cylinder001.")
        width, height = rt.renderWidth, rt.renderHeight
        rt.rendSaveFile = False
        publish()
    except Exception as error:
        report.update(error=str(error), done=True)
        publish()
        return

    def render(output=None):
        options = {"camera": camera, "width": width, "height": height, "vfb": False}
        if output is not None:
            options["outputfile"] = output.as_posix()
        bitmap = rt.render(**options)
        try:
            if output is not None and not output.is_file() and bitmap:
                bitmap.filename = output.as_posix()
                rt.save(bitmap)
        finally:
            if bitmap:
                rt.close(bitmap)

    needs_warmup = engine == 'octane'
    for mat_path, name in data["jobs"]:
        try:
            library = rt.loadTempMaterialLibrary(Path(mat_path).as_posix())
            material = next((entry for entry in library if entry.name == name), None)
            if material is None:
                raise RuntimeError(f"Material '{name}' was not found in {mat_path}.")
            for node in objects:
                node.material = material
            if needs_warmup:
                # Octane can use a different projection on the first render after loading.
                render()
                needs_warmup = False
                publish()
            frame.unlink(missing_ok=True)
            render(frame)
            destination = Path(mat_path).with_name(f"{name}.jpg")
            _save_thumbnail(QImage(str(frame)), destination)
            report["completed"].append(str(destination))
        except Exception as error:
            report["failed"].append([name, str(error)])
        publish()

    report["done"] = True
    publish()


if __name__ == "__main__":
    _run_worker(Path(os.environ["MAB_OCTANE_BATCH"]))
