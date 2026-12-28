precision highp float;
varying vec2 uv;
uniform sampler2D ocean;
uniform sampler2D whale;
uniform sampler2D waves;
uniform vec2 screen;
uniform float time;

vec3 swell(vec2 p) {
  return texture2D(waves, p).rgb - 0.5;
}

void main() {
  float t = time;
  vec2 aspect = screen / min(screen.x, screen.y);
  vec2 p = uv * aspect;
  // Cross currents: large swells carry smaller ripples and broken highlights.
  vec3 a = swell(p * 0.64 + t * vec2(0.015, 0.022));
  vec3 b = swell(p.yx * 1.34 + t * vec2(-0.023, 0.012) + a.xy * 0.015).yxz;
  vec3 c = swell(p * 3.2 + t * vec2(0.033, 0.054) + b.xy * 0.022);
  vec2 normal = a.xy + b.xy * 0.58 + c.xy * 0.36;
  vec2 bend = a.xy * 0.015 + b.xy * 0.009 + c.xy * 0.003;
  vec2 cover = aspect * vec2(1.0, 0.892);
  vec2 seaUV = (uv - 0.5) * cover / max(cover.x, cover.y);
  vec3 water = texture2D(ocean, 0.5 + seaUV * 0.94 + bend).rgb;
  water *= vec3(0.38, 0.82, 0.81) * (0.96 + 0.12 * a.z + 0.09 * b.z);

  // Local coordinates follow the animal. Distort the sprite under the surface,
  // with a travelling stroke from the shoulders towards the tail.
  bool mobile = screen.x <= 760.0;
  vec2 centre = mobile ? vec2(0.5, 0.15) : vec2(mix(0.25, 0.31, smoothstep(840.0, 1260.0, screen.x)), 0.445);
  float size = mobile ? min(screen.x * 0.6, screen.y * 0.30)
                      : min(min(screen.x * 0.47, screen.y * 0.72), screen.x - 464.0);
  float angle = (mobile ? 0.32 : 0.53) + 0.045 * sin(t * 0.38);
  float cs = cos(angle), sn = sin(angle);
  vec2 body = mat2(cs, sn, -sn, cs) * ((uv - centre) * screen / size);
  body += vec2(0.50 - sin(t * 0.30) * 0.046, 0.012 * sin(t * 0.65));
  float tail = 1.0 - smoothstep(0.0, 0.70, body.x);
  float stroke = t * 1.53 - tail * 3.7;
  float lift = 0.057 * tail * sin(stroke);
  vec2 local = body + bend * 0.48;
  local.y = (local.y - lift) * (1.0 - tail * 0.13 * cos(stroke));
  local.y += smoothstep(0.09, 0.28, abs(local.y)) * 0.019 * sin(t * 1.53);
  vec2 sprite = local * vec2(1.0, 762.0/396.0) + vec2(0.0, 0.43);
  vec4 skin = texture2D(whale, clamp(sprite, 0.0, 1.0));
  float edge = max(abs(sprite.x - 0.5), abs(sprite.y - 0.5));
  skin.a *= 1.0 - smoothstep(0.49, 0.5, edge);
  vec2 shade = (local - vec2(0.51, 0.075)) * vec2(1.7, 4.9);
  water *= 0.99 - 0.38 * (1.0 - smoothstep(0.0, 1.0, dot(shade, shade)));
  vec3 color = mix(water, skin.rgb * vec3(0.80, 0.98, 1.0), skin.a * 0.90);

  // Bow waves open out behind the head. The flukes disturb the trail in pulses.
  float x = body.x + bend.x;
  float y = abs(body.y + bend.y * 2.1 + b.z * 0.024);
  float bow = abs(y - 0.21 * sqrt(max(0.0, 0.99 - x)));
  float foam = (1.0 - smoothstep(0.0, 0.059, bow)) * smoothstep(0.36, 0.85, x)
             * (1.0 - smoothstep(0.97, 1.01, x));
  float wake = abs(y - 0.095 + x * 0.26 + 0.04 * sin(1.53 * t - x * 8.0));
  foam += (1.0 - smoothstep(0.0, 0.11, wake)) * smoothstep(-0.43, 0.04, x)
        * (1.0 - smoothstep(0.06, 0.23, x));
  vec3 chop = swell(p * 7.6 + vec2(0.088, -0.05) * t + c.xy * 0.042);
  float froth = swell(p * 21.0 + vec2(0.28, -0.13) * t + chop.xy * 0.03).x;
  normal += chop.xy * 0.31;
  color *= 1.0 + 0.085 * chop.y + 0.055 * c.y;
  float crest = smoothstep(0.20, 0.57, a.z + b.z * 0.48 + c.z * 0.42);
  float glitter = 1.0 - smoothstep(0.028, 0.179, length(normal - vec2(0.27, -0.36)));
  float sun = 1.0 - smoothstep(0.05, 0.94, distance(uv, vec2(0.66, 0.14)));
  float light = (0.08 + 0.33 * sun) * crest + (0.14 + 0.82 * sun) * glitter;
  light += foam * (0.18 + smoothstep(-0.11, 0.49, froth + chop.y + 0.80 * c.z + 0.34 * b.z));
  gl_FragColor = vec4(mix(color, vec3(0.89, 1.0, 1.0), clamp(light, 0.0, 1.0)), 1.0);
}
