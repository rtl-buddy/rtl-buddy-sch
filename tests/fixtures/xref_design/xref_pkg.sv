// Package shared across files: imported by xref_top, referenced by
// explicit scope from xref_leaf (rtl-buddy/rtl_buddy#199 fixture).
package xref_pkg;
  parameter int W = 4;
  typedef logic [W-1:0] word_t;

  function automatic word_t bump(word_t v);
    return v + 1;
  endfunction

  function automatic word_t never_called(word_t v);
    return v;
  endfunction
endpackage
