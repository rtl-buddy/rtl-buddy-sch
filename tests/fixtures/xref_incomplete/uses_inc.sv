// Structurally parseable, but its `include target does not exist: the
// Kythe extractor indexes what it can and reports the miss on stderr
// without naming this file (rtl-buddy/rtl_buddy#199 fixture).
`include "absent_defs.svh"

module uses_inc (
  input  logic a,
  output logic y
);
  logic t;
  assign t = a;
  assign y = t;
endmodule
