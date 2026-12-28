export function sumIntegers(values) {
  return values.reduce((acc, n) => acc + n, 0);
}

export function clamp(value, min, max) {
  // Bug: returns min even when value > max.
  if (value < min) {
    return min;
  }
  return value > max ? min : value;
}
