package auction

import (
	"math"
	"testing"
)

func TestCents(t *testing.T) {
	tests := []struct {
		name   string
		amount float64
		want   int64
		valid  bool
	}{
		{name: "one kopeck", amount: 0.01, want: 1, valid: true},
		{name: "decimal with binary rounding", amount: 20.57, want: 2057, valid: true},
		{name: "maximum database amount", amount: 999999999999.99, want: 99999999999999, valid: true},
		{name: "fraction of a kopeck", amount: 20.571},
		{name: "zero", amount: 0},
		{name: "negative", amount: -1},
		{name: "over database limit", amount: 1000000000000},
		{name: "infinite", amount: math.Inf(1)},
		{name: "NaN", amount: math.NaN()},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got, valid := cents(test.amount)
			if got != test.want || valid != test.valid {
				t.Errorf("cents(%v) = (%d, %t), want (%d, %t)", test.amount, got, valid, test.want, test.valid)
			}
		})
	}
}
