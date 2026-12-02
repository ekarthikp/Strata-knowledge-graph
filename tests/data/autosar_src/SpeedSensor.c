#include "Rte_SpeedSensor.h"
#include "SpeedSensor.h"

#define SpeedSensor_START_SEC_CODE
#include "SpeedSensor_MemMap.h"

static FUNC(uint16, SpeedSensor_CODE) ReadRawSpeed(void)
{
    return Adc_Read(3u);
}

FUNC(void, SpeedSensor_CODE) SpeedSensor_Run10ms(void)
{
    VAR(uint16, AUTOMATIC) speed = ReadRawSpeed();
    if (speed > SPEED_MAX) {
        (void)Rte_Call_Diag_SetEvent(DEM_EVENT_SPEED_RANGE);
    }
    (void)Rte_Write_SpeedOut_Speed(Filter_Apply(speed));
}
