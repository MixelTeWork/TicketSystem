import { useEffect } from "react";
import type { Font } from "../api/fonts";
import { attachFont, detachFont, ticketFont } from "./ticketAssets";

export default function useFont(font: Font)
{
	useEffect(() =>
	{
		const face = ticketFont(font.id, font.type);
		attachFont(face);
		return () => detachFont(face);
	}, [font.id, font.type]);
	return `"font_${font.id}"`;
}
