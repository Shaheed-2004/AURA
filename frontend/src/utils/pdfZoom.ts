export function stepPdfZoom(current: number, direction: 1 | -1): number {
  return Number((current + direction * 0.1).toFixed(3));
}
