/** The XY Plot tab: the server's own page (/xyplot), which compares LoRA files from different training epochs on the same
 * prompt and seed. It is a self-contained page (it also works on its own at /xyplot), shown here in a same-origin frame. */
export function XyPlotFrame({ className = "" }: { className?: string }) {
  return <iframe src="/xyplot" title="XY Plot" className={`block w-full border-0 ${className}`} />;
}

export const XY_PLOT_HINT =
  "Compare LoRA files from different training epochs: the same prompt and seed for every file, stitched into one labeled grid.";
