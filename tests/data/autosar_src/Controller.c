#include "Rte_Controller.h"

FUNC(void, Controller_CODE) Controller_OnSpeed(void)
{
    uint16 speed;
    if (Rte_Read_SpeedIn_Speed(&speed) == RTE_E_OK) {
        Controller_Limit(speed);
    }
}

FUNC(Std_ReturnType, Controller_CODE) Controller_SetEvent(uint16 EventId)
{
    return Dem_SetEventStatus(EventId, DEM_EVENT_STATUS_FAILED);
}

LOCAL_INLINE FUNC(void, Controller_CODE) Controller_Limit(uint16 speed)
{
    (void)speed;
}
