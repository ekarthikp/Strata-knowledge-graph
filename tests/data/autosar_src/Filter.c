#include "SpeedSensor.h"
FUNC(uint16, FILTER_CODE) Filter_Apply(VAR(uint16, AUTOMATIC) raw)
{
    return (uint16)(raw / 2u);
}
