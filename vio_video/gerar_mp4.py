import asyncio
from pathlib import Path
import shutil
import subprocess
from playwright.async_api import async_playwright

BASE_DIR = Path(__file__).parent
HTML_FILE = BASE_DIR / "vio-video.html"
WORK_DIR = BASE_DIR / "_work"
WORK_DIR.mkdir(exist_ok=True)

OUTPUT_MP4 = BASE_DIR / "vio_explicativo.mp4"
DURACOES_CENAS = [4.5, 4.5, 7.5, 6.5, 6.0, 6.5, 9.0, 6.0]


def obter_ffmpeg() -> str:
    sistema_ffmpeg = shutil.which("ffmpeg")
    if sistema_ffmpeg:
        return sistema_ffmpeg

    candidatos = [
        *Path("C:/Users/terci/AppData/Local/Microsoft/WinGet/Packages").glob("**/ffmpeg.exe"),
        *Path("C:/ProgramData/chocolatey/bin").glob("ffmpeg.exe"),
        *Path("C:/Users/terci/scoop/shims").glob("ffmpeg.exe"),
    ]
    for exe in candidatos:
        if exe.exists():
            return str(exe)

    ms_pw = Path.home() / "AppData" / "Local" / "ms-playwright"
    if ms_pw.exists():
        for exe in sorted(ms_pw.glob("ffmpeg-*/ffmpeg*.exe"), reverse=True):
            return str(exe)

    return "ffmpeg"


FFMPEG = obter_ffmpeg()


def converter_para_mp4(gravado_webm: Path, duracao_total: float, destino_mp4: Path):
    cmd = [
        FFMPEG,
        "-y",
        "-i",
        str(gravado_webm),
        "-t",
        str(duracao_total),
        "-vf",
        "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-crf",
        "18",
        "-movflags",
        "+faststart",
        str(destino_mp4),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not destino_mp4.exists() or destino_mp4.stat().st_size == 0:
        # Fallback caso o build do ffmpeg não tenha libx264
        cmd_fb = [
            FFMPEG,
            "-y",
            "-i",
            str(gravado_webm),
            "-t",
            str(duracao_total),
            "-vf",
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30",
            "-c:v",
            "mpeg4",
            "-q:v",
            "2",
            "-pix_fmt",
            "yuv420p",
            str(destino_mp4),
        ]
        res_fb = subprocess.run(cmd_fb, capture_output=True, text=True)
        if res_fb.returncode != 0:
            raise RuntimeError(
                f"Erro no FFmpeg:\n{res.stderr}\n{res_fb.stderr}")


async def gravar_video_mp4():
    duracao_total = sum(DURACOES_CENAS)
    print(f"A usar FFmpeg em: {FFMPEG}")

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 1080, "height": 1920},
            device_scale_factor=1,
            record_video_dir=str(WORK_DIR),
            record_video_size={"width": 1080, "height": 1920},
        )
        page = await context.new_page()
        await page.goto(f"{HTML_FILE.as_uri()}?export=1", wait_until="networkidle")
        await page.evaluate("document.body.classList.add('export-mode')")
        await page.wait_for_timeout(int(duracao_total * 1000) + 400)

        gravado = Path(await page.video.path())
        await context.close()
        await browser.close()

    converter_para_mp4(gravado, duracao_total, OUTPUT_MP4)


async def main():
    if not HTML_FILE.exists():
        raise FileNotFoundError(f"Não encontrei {HTML_FILE}")

    await gravar_video_mp4()
    print(f"Vídeo .mp4 gerado com sucesso em: {OUTPUT_MP4}")


if __name__ == "__main__":
    asyncio.run(main())
