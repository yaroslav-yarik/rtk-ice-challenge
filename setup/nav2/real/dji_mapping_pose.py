"""Provisional DJI pose for lidar mapping only; not calibrated physical Odometry."""
import math


def aligned_attitude(stamp, rows):
    rows=list(rows)
    for (ta,a),(tb,b) in zip(rows,rows[1:]):
        if ta <= stamp <= tb and 0 < tb-ta <= 200000000:
            fraction=(stamp-ta)/(tb-ta)
            yaw=a[0]+fraction*((b[0]-a[0]+180)%360-180)
            return [yaw, a[1]+fraction*(b[1]-a[1]),a[2]+fraction*(b[2]-a[2])]
    return None


class MappingPose:
    def __init__(self, laser_x=.12, laser_y=0., laser_yaw=math.pi):
        self.mount = (laser_x,laser_y,laser_yaw)
        if not all(math.isfinite(v) for v in self.mount):
            raise ValueError('finite mount required')
        self.origin = None
        self.last = None

    def update(self, stamp_ns, position, attitude):
        if len(position)!=3 or len(attitude)!=3 or not all(math.isfinite(v) for v in (*position,*attitude)):
            raise ValueError('invalid SDK pose')
        if type(stamp_ns) is not int or stamp_ns<=0:
            raise ValueError('invalid receipt stamp')
        if self.last is not None and not 0 < (stamp_ns-self.last)/1e9 <= .2:
            raise ValueError('SDK pose discontinuity; reset mapping')
        # Recorded W motion and native reference establish these signs for this assembly.
        x,y = -position[0],position[1]
        heading = -math.radians(attitude[0])
        dx,dy,offset = self.mount
        x,y = x+math.cos(heading)*dx-math.sin(heading)*dy,y+math.sin(heading)*dx+math.cos(heading)*dy
        heading += offset
        if self.origin is None:
            self.origin = (x,y,heading)
        ox,oy,angle = self.origin
        c,s = math.cos(angle),math.sin(angle)
        yaw = (heading-angle+math.pi)%(2*math.pi)-math.pi
        self.last = stamp_ns
        return c*(x-ox)+s*(y-oy),-s*(x-ox)+c*(y-oy),yaw
