module xref_top (
  input  logic            clk,
  input  logic            rst_n,
  output xref_pkg::word_t dout
);
  import xref_pkg::*;

  word_t state;
  word_t nxt;

  // `state` is driven here ...
  always_ff @(posedge clk or negedge rst_n) begin
    if (!rst_n) state <= '0;
    else        state <= nxt;
  end

  // ... and read here.
  always_comb begin
    nxt = bump(state);
  end

  xref_leaf u_leaf (.a(state), .y(dout));
endmodule
