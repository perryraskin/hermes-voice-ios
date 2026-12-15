      // Same head-local coordinates as the eyes, including yaw and nods.
      vec2 lip = spun.xy / eyeScale - vec2(0., eyeY - .068 * uTall);
      float x = lip.x / uMouth.x;
      lip.y -= .007 * x*x * (1. - smoothstep(.003,.018,uMouth.y));
      float opening = length(vec2(x,lip.y/uMouth.y));
      float edge = aa / uMouth.y;
      float mask = 1. - smoothstep(1.-edge,1.+edge,opening);
      vec3 inside = mix(vec3(.072,.047,.095),vec3(.92,.46,.52),
        smoothstep(.3,.86,-lip.y/uMouth.y) * smoothstep(.008,.019,uMouth.y));
      inside = mix(inside, vec3(.99,.96,.92), uMouth.z * smoothstep(.08,.36,lip.y/uMouth.y));
      headColor = mix(headColor, inside, mask);
      headAlpha = max(headAlpha, mask);
