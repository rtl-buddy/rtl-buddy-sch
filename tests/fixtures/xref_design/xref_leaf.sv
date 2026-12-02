module xref_leaf (
  input  xref_pkg::word_t a,
  output xref_pkg::word_t y
);
  assign y = xref_pkg::bump(a);
endmodule
