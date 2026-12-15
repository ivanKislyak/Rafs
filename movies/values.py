from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import total_ordering

@total_ordering
class Rating:
    MIN_RATE = Decimal("0")
    MAX_RATE = Decimal("10")
    
    def __init__(self, value):
        try:
            raw = Decimal(str(value))
            if not raw.is_finite() or not self.MIN_RATE <= raw <= self.MAX_RATE:
                raise ValueError("Beyond the rating scale")
            decimal_value = raw.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if decimal_value == 0:
                decimal_value = Decimal("0.0")
        except InvalidOperation:
            raise ValueError("Value Error")
        self._value = decimal_value

    @property
    def value(self):
        return self._value
    
    def __eq__(self, other):
        if not isinstance(other, Rating):
           return NotImplemented
        return self.value == other.value
    
    def __hash__(self):
        return hash(self.value)
    
    def __lt__(self, other):
        if not isinstance(other, Rating):
           return NotImplemented
        return self.value < other.value
    
    def __str__(self):
        return f"{self.value}/{self.MAX_RATE}"
    
    def __repr__(self):
        return f"{self.__class__.__name__}('{self.value}')"