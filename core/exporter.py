import re
from pathlib import Path


class Exporter:
    @staticmethod
    def to_txt(text, filepath):
        Path(filepath).write_text(text or "", encoding="utf-8")

    @staticmethod
    def to_markdown(text, filepath):
        Path(filepath).write_text(text or "", encoding="utf-8")

    @staticmethod
    def to_srt(segments, filepath):
        if not segments:
            Path(filepath).write_text("", encoding="utf-8")
            return

        lines = []
        for i, seg in enumerate(segments, 1):
            start = Exporter._format_timestamp_srt(seg.get("start", 0))
            end = Exporter._format_timestamp_srt(seg.get("end", 0))
            text = seg.get("text", "")
            lines.append(f"{i}\n{start} --> {end}\n{text}\n")

        Path(filepath).write_text("\n".join(lines), encoding="utf-8")

    @staticmethod
    def to_vtt(segments, filepath):
        if not segments:
            Path(filepath).write_text("WEBVTT\n\n", encoding="utf-8")
            return

        lines = ["WEBVTT\n"]
        for seg in segments:
            start = Exporter._format_timestamp_vtt(seg.get("start", 0))
            end = Exporter._format_timestamp_vtt(seg.get("end", 0))
            text = seg.get("text", "")
            lines.append(f"{start} --> {end}\n{text}\n")

        Path(filepath).write_text("\n".join(lines), encoding="utf-8")

    @staticmethod
    def to_docx(text, filepath, title="Transcription"):
        try:
            import docx
        except Exception as exc:
            raise RuntimeError("python-docx is required for DOCX export") from exc

        doc = docx.Document()
        doc.add_heading(title, 0)
        doc.add_paragraph(text or "")
        doc.save(filepath)

    @staticmethod
    def to_pdf(text, filepath, title="Transcription"):
        try:
            from reportlab.lib.pagesizes import letter
            from reportlab.pdfgen import canvas
        except Exception as exc:
            raise RuntimeError("reportlab is required for PDF export") from exc

        c = canvas.Canvas(filepath, pagesize=letter)
        width, height = letter
        y = height - 50
        for content, font, size, step in ((title, "Helvetica-Bold", 16, 20), (text, "Helvetica", 11, 15)):
            c.setFont(font, size)
            for line in Exporter._wrap(content, font, size, width - 100):
                if y < 50:
                    c.showPage()
                    y = height - 50
                    c.setFont(font, size)
                c.drawString(50, y, line)
                y -= step
            y -= 10
        c.save()

    @staticmethod
    def _wrap(text, font, size, width):
        """Lines that fit the width, keeping every word and the indentation."""
        from reportlab.pdfbase.pdfmetrics import stringWidth

        def fits(part):
            return stringWidth(part, font, size) <= width

        for paragraph in (text or "").splitlines():
            line = ""
            for word in re.findall(r"\s*\S+", paragraph.expandtabs(4)):
                if line and fits(line + word):
                    line += word
                    continue
                if line:
                    yield line
                    word = word.lstrip()
                while not fits(word):  # A long link, for example: continue it on the next line.
                    end = 1
                    while fits(word[:end + 1]):
                        end += 1
                    yield word[:end]
                    word = word[end:]
                line = word
            yield line

    @staticmethod
    def _format_timestamp_srt(seconds):
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds % 1) * 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

    @staticmethod
    def _format_timestamp_vtt(seconds):
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds % 1) * 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"
