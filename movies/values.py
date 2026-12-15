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
            raise ValueError(
                f"Rating {value!r} is out of bounds: expected a finite number between {self.MIN_RATE} and {self.MAX_RATE}."
            )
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


@total_ordering
class Runtime:
    MAX_MINUTES = 60
    HOUR_VALUE = "h"
    MINUTE_VALUE = "min"
    
    def __init__(self, minutes: int):
        if not isinstance(minutes, int) or isinstance(minutes, bool):
            raise ValueError("Non-computable value type") 
        if isinstance(minutes, int) and int(minutes) < 0:
            raise ValueError("The number of minutes cannot be less than 0")
        self._minutes = minutes

    @classmethod
    def from_string(cls, text):
        if text == '':
            raise ValueError("You cannot pass an empty string")
        
        try:
            integer_txt = int(text)
        except ValueError: 
            pass
        else:
            return cls(integer_txt)
        
        if cls.HOUR_VALUE in text:
            hours, _, right = text.rpartition(cls.HOUR_VALUE)
            minutes, _, _ = (
                right.rpartition(cls.MINUTE_VALUE)
                if cls.MINUTE_VALUE in text
                else (0, None, None)
            )
            return cls((int(hours) * cls.MAX_MINUTES) + int(minutes))
        elif cls.MINUTE_VALUE in text:
            minutes, _, _ = text.rpartition(cls.MINUTE_VALUE)
            return cls(int(minutes))        
        else:
            raise ValueError(f"A string is not a computable type. To specify hours, use '{cls.HOUR_VALUE}' and for minutes, use {cls.MINUTE_VALUE}")

    @property
    def minutes(self):
        return self._minutes
    
    def __add__(self, other):
        if not isinstance(other, Runtime):
            return NotImplemented
        return type(self)(self.minutes + other.minutes)
        
    def __radd__(self, other):
        if other == 0:
            return self
        if not isinstance(other, Runtime):
            return NotImplemented
        return type(self)(other.minutes + self.minutes)
    
    def __eq__(self, other):
        if not isinstance(other, Runtime):
            return NotImplemented
        return self.minutes == other.minutes
    
    def __lt__(self, other):
        if not isinstance(other, Runtime):
           return NotImplemented
        return self.minutes < other.minutes
    
    def __hash__(self):
        return hash(self.minutes)
    
    def __str__(self):
        hours, minutes = divmod(self.minutes, self.MAX_MINUTES)
        if hours > 0:
            if minutes == 0:
                return f"{hours} {self.HOUR_VALUE}"
            return f"{hours} {self.HOUR_VALUE} {minutes} {self.MINUTE_VALUE}"
        return f"{minutes} {self.MINUTE_VALUE}"
    
    def __repr__(self):
        return f"{self.__class__.__name__}({self.minutes})"
