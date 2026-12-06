import { CSSProperties, PointerEvent as ReactPointerEvent, useState } from 'react';
import coreExplodedUrl from '@/asset/hydra/core_exploded.webp';
import failoverHandoffUrl from '@/asset/hydra/failover_handoff.webp';
import heroShatterUrl from '@/asset/hydra/hero_shatter.webp';
import swarmTotemUrl from '@/asset/hydra/swarm_totem.webp';
import { useLayoutStore } from '@/store/layoutStore';

export type HydraSculptureVariant = 'hero' | 'core' | 'failover' | 'swarm';

interface SculptureSpec {
  src: string;
  width: number;
  height: number;
  defaultAlt: string;
}

const SCULPTURE_SPECS: Record<HydraSculptureVariant, SculptureSpec> = {
  hero: {
    src: heroShatterUrl,
    width: 960,
    height: 540,
    defaultAlt:
      'Escultura 3D da Hydra em obsidiana com a cabeça central se fragmentando em cobre e duas cabeças laterais prontas para assumir',
  },
  core: {
    src: coreExplodedUrl,
    width: 560,
    height: 560,
    defaultAlt:
      'Busto 3D da Hydra em vista explodida revelando o núcleo luminoso de coordenação de agentes',
  },
  failover: {
    src: failoverHandoffUrl,
    width: 640,
    height: 480,
    defaultAlt:
      'Escultura 3D da Hydra com uma cabeça em colapso e outra cabeça intacta assumindo a execução',
  },
  swarm: {
    src: swarmTotemUrl,
    width: 384,
    height: 384,
    defaultAlt: 'Totem 3D da Hydra dividindo um pedido em três frentes coordenadas de agentes',
  },
};

export interface HydraSculptureProps {
  variant: HydraSculptureVariant;
  alt?: string;
  priority?: boolean;
  className?: string;
}

function canAnimatePointerTilt(reducedMotion: boolean): boolean {
  if (reducedMotion || typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return (
    window.matchMedia('(hover: hover) and (pointer: fine)').matches &&
    !window.matchMedia('(prefers-reduced-motion: reduce)').matches
  );
}

export function HydraSculpture({
  variant,
  alt,
  priority = false,
  className = '',
}: HydraSculptureProps) {
  const reducedMotion = useLayoutStore((s) => s.reducedMotion);
  const [tilt, setTilt] = useState<{ rx: number; ry: number }>({ rx: 0, ry: 0 });
  const spec = SCULPTURE_SPECS[variant];
  const resolvedAlt = alt ?? spec.defaultAlt;

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!canAnimatePointerTilt(reducedMotion)) {
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    if (!rect.width || !rect.height) {
      return;
    }
    const nx = (event.clientX - rect.left) / rect.width - 0.5;
    const ny = (event.clientY - rect.top) / rect.height - 0.5;
    setTilt({
      rx: Number((-ny * 8).toFixed(2)),
      ry: Number((nx * 10).toFixed(2)),
    });
  };

  const handlePointerLeave = () => {
    if (tilt.rx !== 0 || tilt.ry !== 0) {
      setTilt({ rx: 0, ry: 0 });
    }
  };

  const style =
    !reducedMotion && (tilt.rx !== 0 || tilt.ry !== 0)
      ? ({
          '--hydra-rx': `${tilt.rx}deg`,
          '--hydra-ry': `${tilt.ry}deg`,
        } as CSSProperties)
      : undefined;

  return (
    <div
      data-testid={`hydra-sculpture-${variant}`}
      data-variant={variant}
      style={style}
      onPointerMove={handlePointerMove}
      onPointerLeave={handlePointerLeave}
      className={`hydra-sculpture hydra-sculpture-${variant}${className ? ` ${className}` : ''}`}
    >
      <img
        src={spec.src}
        alt={resolvedAlt}
        aria-hidden={resolvedAlt === '' ? true : undefined}
        width={spec.width}
        height={spec.height}
        loading={priority ? 'eager' : 'lazy'}
        decoding="async"
        className="hydra-sculpture-img"
      />
    </div>
  );
}
