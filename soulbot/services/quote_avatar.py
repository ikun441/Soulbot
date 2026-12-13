"""Compose a validated speaker avatar without giving the browser network access."""

from io import BytesIO

from PIL import Image, ImageDraw, ImageOps

from soulbot.services.media_service import MediaError, inspect_image


def compose_avatar(card, avatar):
    inspect_image(card)
    inspect_image(avatar)
    with Image.open(BytesIO(card)) as source, Image.open(BytesIO(avatar)) as portrait:
        if source.width < 200 or source.height < 100:
            raise MediaError("卡片尺寸过小，无法合成头像")
        result = source.convert("RGB")
        size = min(76, result.width // 8, result.height // 4)
        face = ImageOps.fit(portrait.convert("RGB"), (size, size))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        # The reserved top-right area is outside the card's title/body text.
        result.paste(face, (result.width - size - 40, 26), mask)
        output = BytesIO()
        result.save(output, format="PNG")
        content = output.getvalue()
        inspect_image(content)
        return content
