from pydantic import BaseModel, Field


class RenderScriptRequest(BaseModel):
    language: str = Field(..., pattern="^(de|en|fr)$")
    hook_text: str
    offer_headline: str
    price_label: str
    disclaimer_text: str
    video_clip_url: str = "https://mock-cdn.dominos.ch/sample_fal_pizza_clip.mp4"
    voiceover_audio_url: str = "https://mock-cdn.dominos.ch/sample_elevenlabs_vo.mp3"
    duration_seconds: float = 12.0


def build_creatomate_renderscript(req: RenderScriptRequest) -> dict:
    """Build an editable Creatomate RenderScript JSON (9:16 vertical Reel/TikTok)."""
    return {
        "output_format": "mp4",
        "width": 1080,
        "height": 1920,
        "frame_rate": 30,
        "duration": req.duration_seconds,
        "metadata": {
            "language": req.language,
            "brand": "Dominos Switzerland",
            "editable_in": "Creatomate RenderScript",
        },
        "elements": [
            {
                "id": "bg_ai_video",
                "name": "Background AI Video (fal.ai)",
                "type": "video",
                "track": 1,
                "time": 0,
                "duration": req.duration_seconds,
                "source": req.video_clip_url,
                "fit": "cover",
                "volume": "0%",
            },
            {
                "id": "voiceover_track",
                "name": f"Voiceover ({req.language.upper()} ElevenLabs)",
                "type": "audio",
                "track": 2,
                "time": 0,
                "duration": req.duration_seconds,
                "source": req.voiceover_audio_url,
                "volume": "100%",
            },
            {
                "id": "brand_top_bar",
                "name": "Domino's Brand Accent Bar",
                "type": "shape",
                "track": 3,
                "time": 0,
                "duration": req.duration_seconds,
                "x": "50%",
                "y": "8%",
                "width": "90%",
                "height": "110 px",
                "fill_color": "#006491",
                "border_radius": 24,
            },
            {
                "id": "hook_caption",
                "name": "Opening Hook Text",
                "type": "text",
                "track": 4,
                "time": 0.2,
                "duration": 4.0,
                "x": "50%",
                "y": "24%",
                "width": "86%",
                "text": req.hook_text,
                "font_family": "Montserrat",
                "font_weight": "800",
                "font_size": "72 px",
                "fill_color": "#FFFFFF",
                "background_color": "rgba(227, 24, 55, 0.92)",
                "background_x_padding": "24%",
                "background_y_padding": "12%",
                "background_border_radius": "16%",
                "x_alignment": "50%",
            },
            {
                "id": "offer_callout",
                "name": "Approved Offer & Price",
                "type": "text",
                "track": 4,
                "time": 4.2,
                "duration": max(req.duration_seconds - 4.4, 3.0),
                "x": "50%",
                "y": "68%",
                "width": "88%",
                "text": f"{req.offer_headline}\n{req.price_label}",
                "font_family": "Montserrat",
                "font_weight": "800",
                "font_size": "64 px",
                "fill_color": "#FFFFFF",
                "background_color": "rgba(0, 100, 145, 0.92)",
                "background_x_padding": "22%",
                "background_y_padding": "14%",
                "background_border_radius": "18%",
                "x_alignment": "50%",
            },
            {
                "id": "legal_disclaimer",
                "name": f"Legal Disclaimer ({req.language.upper()})",
                "type": "text",
                "track": 5,
                "time": 0,
                "duration": req.duration_seconds,
                "x": "50%",
                "y": "92%",
                "width": "90%",
                "text": req.disclaimer_text,
                "font_family": "Montserrat",
                "font_weight": "500",
                "font_size": "24 px",
                "fill_color": "#F8FAFC",
                "background_color": "rgba(15, 23, 42, 0.72)",
                "x_alignment": "50%",
            },
        ],
    }
